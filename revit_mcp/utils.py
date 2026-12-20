# -*- coding: utf-8 -*-
from pyrevit import DB
import traceback
import logging

logger = logging.getLogger(__name__)


class _FailureSwallower(DB.IFailuresPreprocessor):
    """Resolve Revit failures during a transaction without ever showing a modal
    dialog. Warnings are deleted (the operation proceeds); if any error-severity
    failure is present, the transaction is rolled back. Either way the headless
    Routes server keeps running instead of hanging on a dialog.

    The text of each error is kept in ``self.errors`` so commit_transaction()
    can tell the caller why Revit rolled the change back."""

    def __init__(self):
        self.errors = []

    def PreprocessFailures(self, failuresAccessor):
        try:
            # Delete all warnings so they don't block (operation continues).
            failuresAccessor.DeleteAllWarnings()
            # If any genuine errors remain, roll back rather than go modal.
            rollback = False
            for f in failuresAccessor.GetFailureMessages():
                if f.GetSeverity() == DB.FailureSeverity.Error:
                    rollback = True
                    try:
                        self.errors.append(f.GetDescriptionText())
                    except Exception:
                        self.errors.append("Revit reported an error")
            if rollback:
                return DB.FailureProcessingResult.ProceedWithRollBack
        except Exception:
            pass
        return DB.FailureProcessingResult.Continue


# Preprocessor per open transaction (keyed by id), read by commit_transaction().
_PREPROCESSORS = {}


def suppress_warnings(transaction):
    """Configure a transaction so Revit failures never block on a modal dialog.

    Essential for unattended/headless operation: without this, a routine Revit
    warning (e.g. overlapping walls) OR an error (e.g. "Can't cut instance out
    of Wall") pops a modal dialog that blocks the Routes server indefinitely —
    every later request then times out until a human clicks the dialog.

    Warnings are auto-deleted (operation proceeds); errors roll the transaction
    back cleanly. Call right after transaction.Start(). Best-effort — never raises.
    """
    try:
        opts = transaction.GetFailureHandlingOptions()
        opts.SetForcedModalHandling(False)
        opts.SetClearAfterRollback(True)
        preprocessor = _FailureSwallower()
        opts.SetFailuresPreprocessor(preprocessor)
        _PREPROCESSORS[id(transaction)] = preprocessor
        transaction.SetFailureHandlingOptions(opts)
    except Exception:
        pass


def commit_transaction(transaction):
    """Commit and report whether Revit actually kept the change.

    Revit does not raise when a failure rolls a transaction back at commit
    time (the failure preprocessor above asks it to): ``Commit()`` just
    returns ``RolledBack``. Routes must therefore check the status, or they
    report success for elements that no longer exist.

    Returns None when committed, otherwise a message explaining the rollback.
    """
    preprocessor = _PREPROCESSORS.pop(id(transaction), None)
    status = transaction.Commit()
    if status == DB.TransactionStatus.Committed:
        return None
    reasons = list(preprocessor.errors) if preprocessor else []
    if reasons:
        return "Revit rolled the change back: {}".format("; ".join(reasons))
    return "Revit did not commit the change (transaction status: {})".format(status)


# Tool units for Double parameters: lengths in mm, areas in m2, volumes in m3,
# angles in degrees. Revit stores feet, square feet, cubic feet and radians.
_FALLBACK_FACTORS = {
    "length": 1.0 / 304.8,
    "area": 1.0 / (0.3048 ** 2),
    "volume": 1.0 / (0.3048 ** 3),
    "angle": 3.141592653589793 / 180.0,
}


def _double_kind(param):
    """'length' | 'area' | 'volume' | 'angle' | None for a Double parameter."""
    try:  # Revit 2022+: ForgeTypeId specs
        spec = param.Definition.GetDataType()
        for kind, spec_name in (("length", "Length"), ("area", "Area"),
                                ("volume", "Volume"), ("angle", "Angle")):
            if spec == getattr(DB.SpecTypeId, spec_name):
                return kind
        return None
    except Exception:
        pass
    try:  # Revit 2021 and earlier: ParameterType
        ptype = param.Definition.ParameterType
        for kind, name in (("length", "Length"), ("area", "Area"),
                           ("volume", "Volume"), ("angle", "Angle")):
            if ptype == getattr(DB.ParameterType, name):
                return kind
    except Exception:
        pass
    return None


def _to_internal(value, kind):
    unit_names = {"length": "Millimeters", "area": "SquareMeters",
                  "volume": "CubicMeters", "angle": "Degrees"}
    try:
        unit = getattr(DB.UnitTypeId, unit_names[kind])
        return DB.UnitUtils.ConvertToInternalUnits(value, unit)
    except Exception:
        return value * _FALLBACK_FACTORS[kind]


def _from_internal(value, kind):
    unit_names = {"length": "Millimeters", "area": "SquareMeters",
                  "volume": "CubicMeters", "angle": "Degrees"}
    try:
        unit = getattr(DB.UnitTypeId, unit_names[kind])
        return DB.UnitUtils.ConvertFromInternalUnits(value, unit)
    except Exception:
        return value / _FALLBACK_FACTORS[kind]


def param_to_tool_units(param):
    """A Double parameter's value in tool units (mm, m2, m3, degrees)."""
    kind = _double_kind(param)
    value = param.AsDouble()
    return _from_internal(value, kind) if kind else value


def set_parameter_value(param, value):
    """Set ``param`` from a tool-supplied value; return None or an error message.

    Double parameters take numbers in tool units (length mm, area m2, volume
    m3, angle degrees) and convert them to Revit's internal units. A string
    that is not a plain number (e.g. "3000 mm" or "12'-6\"") is passed to
    ``SetValueString``, which parses it in the project's display units.
    """
    storage = param.StorageType
    if storage == DB.StorageType.String:
        param.Set("" if value is None else str(value))
        return None
    if storage == DB.StorageType.Integer:
        if isinstance(value, bool):
            value = 1 if value else 0
        elif str(value).strip().lower() in ("yes", "true"):
            value = 1
        elif str(value).strip().lower() in ("no", "false"):
            value = 0
        param.Set(int(float(value)))
        return None
    if storage == DB.StorageType.Double:
        try:
            number = float(value)
        except (TypeError, ValueError):
            if param.SetValueString(str(value)):
                return None
            return "Could not parse '{}' for this parameter".format(value)
        kind = _double_kind(param)
        param.Set(_to_internal(number, kind) if kind else number)
        return None
    if storage == DB.StorageType.ElementId:
        param.Set(make_element_id(value))
        return None
    return "Unsupported parameter storage type: {}".format(storage)


def normalize_string(text):
    """Safely normalize string values to ASCII-safe output."""
    if text is None:
        return "Unnamed"
    try:
        return str(text).strip().encode('ascii', 'replace').decode('ascii')
    except Exception:
        return "Unnamed"


def sanitize_string(text):
    """Sanitize a string to be ASCII-safe for JSON serialization."""
    if text is None:
        return "Unnamed"
    try:
        return str(text).encode('ascii', 'replace').decode('ascii')
    except Exception:
        return "Unnamed"


def get_element_name(element):
    """
    Get the name of a Revit element.
    Useful for both FamilySymbol and other elements.
    Returns ASCII-safe string for JSON serialization.
    """
    try:
        name = element.Name
    except AttributeError:
        name = DB.Element.Name.__get__(element)
    return sanitize_string(name)


def get_element_id_value(element_or_id):
    """
    Extract an integer element ID from an Element or ElementId.
    Accepts both a full Revit Element and a raw ElementId (duck typing).
    Compatible with Revit 2024, 2025, 2026, and 2027.
    Returns a plain Python int for JSON serialization.
    Raises ValueError if the ID cannot be extracted or input is None.
    """
    if element_or_id is None:
        raise ValueError("Cannot extract ElementId from None")
    try:
        eid = element_or_id.Id if hasattr(element_or_id, "Id") else element_or_id
    except Exception:
        raise ValueError("Cannot extract ElementId from input: {}".format(
            type(element_or_id).__name__))
    try:
        return int(eid.Value)
    except (AttributeError, TypeError):
        pass
    try:
        return int(eid.IntegerValue)
    except (AttributeError, TypeError):
        raise ValueError("Cannot read ID value from: {}".format(
            type(element_or_id).__name__))


def make_element_id(id_value):
    """
    Create a DB.ElementId from an integer value.
    Compatible with Revit 2024, 2025, 2026, and 2027.
    Tries System.Int64 constructor first (2024+), falls back to int.
    Raises ValueError if the ElementId cannot be created or input is invalid.
    """
    if id_value is None:
        raise ValueError("Cannot create ElementId from None")
    try:
        int_val = int(id_value)
    except (TypeError, ValueError):
        raise ValueError("Cannot create ElementId from {}: not a valid integer".format(
            repr(id_value)))
    try:
        import System
        return DB.ElementId(System.Int64(int_val))
    except (TypeError, OverflowError, ImportError):
        pass
    try:
        return DB.ElementId(int_val)
    except Exception as e:
        raise ValueError("Cannot create ElementId from {}: {}".format(
            id_value, str(e)))


def find_family_symbol_safely(doc, target_family_name, target_type_name=None):
    """
    Safely find a family symbol by name.
    Uses get_element_name() for consistent string handling in IronPython.
    """
    try:
        collector = DB.FilteredElementCollector(doc).OfClass(DB.FamilySymbol)

        for symbol in collector:
            try:
                fam_name = sanitize_string(symbol.Family.Name)
            except Exception:
                continue
            if fam_name == target_family_name:
                if not target_type_name or get_element_name(symbol) == target_type_name:
                    return symbol
        return None
    except Exception as e:
        logger.error("Error finding family symbol: %s", str(e))
        return None
