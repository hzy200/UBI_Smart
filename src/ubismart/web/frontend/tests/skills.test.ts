import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  activeVersion,
  formatBytes,
  skillActions,
} from '../src/admin/lib/skills';
import type { SkillRow, SkillVersion } from '../src/admin/types';

function version(overrides: Partial<SkillVersion> = {}): SkillVersion {
  return {
    skill_id: 'demo',
    version: '1',
    sha256: 'a'.repeat(64),
    size_bytes: 1024,
    unpacked_size: 2048,
    file_count: 2,
    storage_key: 'demo/aaa',
    uploaded_by: 'admin',
    uploaded_at: '2026-11-20T00:00:00+00:00',
    approval_status: 'pending',
    approved_by: '',
    approved_at: '',
    reject_reason: '',
    state: 'inactive',
    activated_at: '',
    superseded_at: '',
    ...overrides,
  };
}

test('skill actions follow role and four-eyes rules', () => {
  const admin = skillActions('admin', 'admin', version());
  assert.equal(admin.canUpload, true);
  assert.equal(admin.canApprove, false); // 不能批自己上传的
  assert.equal(admin.canActivate, false); // 尚未批准

  const approver = skillActions('approver', 'reviewer', version());
  assert.equal(approver.canUpload, false);
  assert.equal(approver.canApprove, true);
  assert.equal(approver.canActivate, false);

  const approved = version({ approval_status: 'approved' });
  assert.equal(
    skillActions('owner', 'admin', approved).canActivate,
    true,
  );
  assert.equal(
    skillActions('auditor', 'auditor', approved).canActivate,
    false,
  );
  assert.equal(
    skillActions('auditor', 'auditor', approved).canApprove,
    false,
  );
});

test('active version and byte formatting', () => {
  const skill = {
    versions: [
      version({ version: '1', state: 'superseded' }),
      version({ version: '2', state: 'active' }),
    ],
  } as SkillRow;
  assert.equal(activeVersion(skill)?.version, '2');
  assert.equal(formatBytes(512), '512 B');
  assert.equal(formatBytes(2048), '2.0 KB');
  assert.equal(formatBytes(3 * 1024 * 1024), '3.0 MB');
});
