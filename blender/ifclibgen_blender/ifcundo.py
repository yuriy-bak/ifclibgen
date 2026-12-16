"""Run add-on operators through Bonsai's IFC transaction.

Without it Blender's undo (Ctrl+Z) and redo-last (F9) restore the Blender scene but
only part of the IFC: direct ifcopenshell.api edits are not recorded, so F9 re-runs
an operator on an already changed model. Wrapped, the whole operator is one IFC
history event that Bonsai rolls back with the Blender undo step, like its own tools.
"""


def _rna_idname(cls):
    mod, name = cls.bl_idname.split(".", 1)
    return f"{mod.upper()}_OT_{name}"


def _is_last_operator(context, cls):
    try:
        ops = context.window_manager.operators
        return len(ops) > 0 and ops[-1].bl_idname == _rna_idname(cls)
    except Exception:
        return False


def ifc_undo(cls):
    """Class decorator for an operator whose execute() changes the IFC model.

    Also keeps F9 working: Blender checks poll() on the model as it is *after* the
    operator, before undoing it, and silently skips the redo if poll fails (the
    operator usually changed the selection). So poll also passes for the last
    operator; execute() checks the real poll and cancels with a message if a
    direct click has nothing to work on."""
    run = cls.execute
    real_poll = cls.poll if hasattr(cls, "poll") else None

    if real_poll is not None:
        def poll(c, context):
            return bool(real_poll(context)) or _is_last_operator(context, c)
        cls.poll = classmethod(poll)

    def checked(self, context):
        # F9 runs the operator right after Blender reloads the previous undo step, before
        # the scene is evaluated: matrices and bounding boxes of the objects are still
        # those of the undone result. Evaluate first, so the operator sees the real state.
        try:
            context.view_layer.update()
        except Exception:
            pass
        if real_poll is not None and not real_poll(context):
            self.report({"ERROR"}, "Select what this tool works on first")
            return {"CANCELLED"}
        return run(self, context)

    def _execute(self, context):
        self._result = checked(self, context) or {"FINISHED"}
        return self._result

    def execute(self, context):
        try:
            from bonsai.bim.ifc import IfcStore
        except ImportError:
            return checked(self, context)
        self._result = {"FINISHED"}
        IfcStore.execute_ifc_operator(self, context)
        return self._result

    execute.__doc__ = run.__doc__
    cls.execute = execute
    cls._execute = _execute
    cls.transaction_key = ""
    cls.transaction_data = None
    return cls
