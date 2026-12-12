import { getToolPackageNavLabel as _getToolPackageNavLabel } from '../flops-chat-ui/ToolBlock/utils.js';

export const TOOL_PACKAGE_NAV_NAMES = ['open_tool_packages', 'close_tool_packages'];

export function isToolPackageNav(name) {
  return TOOL_PACKAGE_NAV_NAMES.includes(name);
}

export function getToolPackageNavLabel(name, args, result = null, status = null) {
  return _getToolPackageNavLabel(name, args, result, status);
}
