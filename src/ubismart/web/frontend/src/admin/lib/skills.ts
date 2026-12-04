import type { SkillRow, SkillVersion } from '../types';

export type SkillRole = 'owner' | 'admin' | 'approver' | 'auditor' | 'member';

export interface SkillActions {
  canUpload: boolean;
  canApprove: boolean;
  canActivate: boolean;
  canDisable: boolean;
  canDelete: boolean;
}

/** 前端只按角色隐藏入口；真正的授权仍由后端 AdminDep/ApproverDep 判定。 */
export function skillActions(
  role: SkillRole,
  username: string,
  version?: SkillVersion,
): SkillActions {
  const isAdmin = role === 'owner' || role === 'admin';
  const isApprover = isAdmin || role === 'approver';
  return {
    canUpload: isAdmin,
    canApprove:
      Boolean(version) &&
      isApprover &&
      version?.approval_status === 'pending' &&
      version?.uploaded_by !== username,
    canActivate:
      Boolean(version) &&
      isAdmin &&
      version?.approval_status === 'approved' &&
      version?.state !== 'active',
    canDisable: isAdmin,
    canDelete: isAdmin,
  };
}

export function activeVersion(skill: SkillRow): SkillVersion | undefined {
  return skill.versions.find((item) => item.state === 'active');
}

export function formatBytes(size: number): string {
  const value = Math.max(0, Number(size) || 0);
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}
