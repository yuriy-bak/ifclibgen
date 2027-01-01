"""IFC Library Tools for Blender + Bonsai.

- Dock: moves the active IFC element so that one of its free ports meets a free
  port of the other selected element, and connects the two ports.
- Mesh -> IFC type: ports are placed on faces of a plain mesh, then the mesh is
  written as a type to a library folder (a package plus a rebuilt group .ifc
  file, same format as the ifclibgen command line), and optionally placed in
  the open project instead of the mesh.
- Ducts: duct segment types made on the fly by size; fittings (bend,
  transition, tee, tap, cap) at the cursor or between two selected segments,
  silencers; duct sections.
- Selected Segment: family (catalogue) and size of the active segment, changed in place.
- Systems: new system from the catalogue, spread a system along port connections, colour by
  system (IFC styles).
- Update types from library: changed types are replaced in the project, element
  ports are moved (connections stay), a short report lists what to check.

The library core (ifclibgen) is bundled inside this add-on by blender/build.py.
Needs Bonsai for everything that touches the open IFC project.
"""

import bpy

from . import dock, ducts, equipment, fitting_ui, flow_ui, inline_ui, mesh_type, props, resection, segment_ui, systems_ui, terminals, ui, update_types

classes = []


def register():
    classes[:] = props.classes + dock.make_classes() + mesh_type.classes + ui.classes + update_types.classes + ducts.classes + terminals.classes + systems_ui.classes + fitting_ui.classes + resection.classes + segment_ui.classes + inline_ui.classes + flow_ui.classes + equipment.classes + equipment.make_classes()
    for c in classes:
        bpy.utils.register_class(c)
    props.register()
    dock.register()
    update_types.register()
    ducts.register()
    fitting_ui.register()
    inline_ui.register()
    resection.register()
    segment_ui.register()
    flow_ui.register()
    equipment.register()


def unregister():
    equipment.unregister()
    flow_ui.unregister()
    segment_ui.unregister()
    resection.unregister()
    inline_ui.unregister()
    fitting_ui.unregister()
    ducts.unregister()
    update_types.unregister()
    dock.unregister()
    props.unregister()
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    classes.clear()
