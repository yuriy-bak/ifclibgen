"""Run add-on operators through Bonsai's IFC transaction.

Without it Blender's undo (Ctrl+Z) and redo-last (F9) restore the Blender scene but
only part of the IFC: direct ifcopenshell.api edits are not recorded, so F9 re-runs
an operator on an already changed model. Wrapped, the whole operator is one IFC
history event that Bonsai rolls back with the Blender undo step, like its own tools.
"""


def ifc_undo(cls):
    """Class decorator for an operator whose execute() changes the IFC model."""
    run = cls.execute

    def _execute(self, context):
        self._result = run(self, context) or {"FINISHED"}
        return self._result

    def execute(self, context):
        try:
            from bonsai.bim.ifc import IfcStore
        except ImportError:
            return run(self, context)
        self._result = {"FINISHED"}
        IfcStore.execute_ifc_operator(self, context)
        return self._result

    execute.__doc__ = run.__doc__
    cls.execute = execute
    cls._execute = _execute
    cls.transaction_key = ""
    cls.transaction_data = None
    return cls
