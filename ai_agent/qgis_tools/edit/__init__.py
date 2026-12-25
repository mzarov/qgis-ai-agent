from ai_agent.qgis_tools.edit.delete_features import DeleteFeaturesTool
from ai_agent.qgis_tools.edit.merge_features import MergeFeaturesTool
from ai_agent.qgis_tools.edit.update_attributes import UpdateAttributesTool
from ai_agent.qgis_tools.edit.update_geometry import UpdateGeometryTool

EDIT_TOOLS = [
    UpdateAttributesTool(),
    UpdateGeometryTool(),
    MergeFeaturesTool(),
    DeleteFeaturesTool(),
]
