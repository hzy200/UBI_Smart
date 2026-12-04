import { useEffect, useState } from 'react';
import { api } from '../api';
import type {
  AdminUser,
  SkillPreview,
  SkillRow,
  SkillVersion,
} from '../types';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { EmptyState } from '../components/EmptyState';
import { Icon } from '../components/Icons';
import type { Notify } from '../components/Toasts';
import { useAdminI18n } from '../i18n';
import { activeVersion, formatBytes, skillActions } from '../lib/skills';

type ConfirmKind = 'disable' | 'delete';

export function Skills({
  notify,
  user,
}: {
  notify: Notify;
  user: AdminUser;
}) {
  const { t } = useAdminI18n();
  const [rows, setRows] = useState<SkillRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState('');
  const [uploading, setUploading] = useState(false);
  const [preview, setPreview] = useState<SkillPreview | null>(null);
  const [confirm, setConfirm] = useState<{
    kind: ConfirmKind;
    skillId: string;
  } | null>(null);

  async function refresh() {
    try {
      const data = await api.skills();
      setRows(data.skills);
    } catch (err) {
      notify(String(err), 'error');
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void refresh();
  }, []);

  async function run(
    key: string,
    task: () => Promise<unknown>,
    message: string,
  ) {
    setBusy(key);
    try {
      await task();
      notify(message);
      await refresh();
    } catch (err) {
      notify(String(err), 'error');
    } finally {
      setBusy('');
    }
  }

  async function upload(file?: File) {
    if (!file) return;
    setUploading(true);
    try {
      await api.uploadSkill(file);
      notify(t('skillUploaded'));
      await refresh();
    } catch (err) {
      notify(String(err), 'error');
    } finally {
      setUploading(false);
    }
  }

  async function openPreview(skillId: string, version: string) {
    try {
      const data = await api.skillPreview(skillId, version);
      setPreview(data.skill);
    } catch (err) {
      notify(String(err), 'error');
    }
  }

  async function confirmAction() {
    if (!confirm) return;
    const { kind, skillId } = confirm;
    setConfirm(null);
    if (kind === 'disable') {
      await run(
        `disable:${skillId}`,
        () => api.disableSkill(skillId),
        t('skillDisabled'),
      );
    } else {
      await run(
        `delete:${skillId}`,
        () => api.deleteSkill(skillId),
        t('skillDeleted'),
      );
    }
  }

  const uploadActions = skillActions(user.role, user.username);
  const writable = uploadActions.canUpload;

  return (
    <section className="page">
      <div className="page-head">
        <div>
          <p className="hint">{t('skillsHint')}</p>
        </div>
      </div>

      {writable && (
        <div className="card skill-upload">
          <div>
            <strong>{t('skillsUpload')}</strong>
            <p className="hint">{t('skillsUploadHint')}</p>
          </div>
          <label className={`btn primary ${uploading ? 'disabled' : ''}`}>
            <Icon name="plus" />
            {uploading ? t('skillsUploading') : t('skillsChooseFile')}
            <input
              type="file"
              accept=".zip,application/zip"
              hidden
              disabled={uploading}
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = '';
                void upload(file);
              }}
            />
          </label>
        </div>
      )}

      {loading ? (
        <div className="table-skeleton" aria-label={t('loadingLabel')}>
          {[0, 1, 2].map((item) => (
            <span key={item} className="skeleton-card" />
          ))}
        </div>
      ) : rows.length === 0 ? (
        <EmptyState
          title={t('noSkillsTitle')}
          hint={t('noSkillsHint')}
        />
      ) : (
        rows.map((skill) => {
          const current =
            skill.current_version || activeVersion(skill)?.version || '';
          return (
            <div className="card skill-card" key={skill.skill_id}>
              <div className="skill-head">
                <div>
                  <strong>{skill.name}</strong>
                  <p className="hint">{skill.description}</p>
                  <small className="mono">{skill.skill_id}</small>
                </div>
                <div className="skill-meta">
                  <span className={`pill ${statusClass(skill.status)}`}>
                    {t(`skillStatus${capitalize(skill.status)}`)}
                  </span>
                  <span className="pill">
                    {t('skillCurrentVersion')}: {current || '—'}
                  </span>
                  {writable && skill.status === 'active' && (
                    <button
                      className="btn small"
                      disabled={busy === `disable:${skill.skill_id}`}
                      onClick={() =>
                        setConfirm({
                          kind: 'disable',
                          skillId: skill.skill_id,
                        })
                      }
                    >
                      {t('skillDisable')}
                    </button>
                  )}
                  {writable && skill.status !== 'deleted' && (
                    <button
                      className="btn small danger"
                      disabled={busy === `delete:${skill.skill_id}`}
                      onClick={() =>
                        setConfirm({
                          kind: 'delete',
                          skillId: skill.skill_id,
                        })
                      }
                    >
                      {t('skillDelete')}
                    </button>
                  )}
                </div>
              </div>

              <div className="table-card">
                <table className="table">
                  <thead>
                    <tr>
                      <th>{t('skillVersion')}</th>
                      <th>{t('skillApproval')}</th>
                      <th>{t('skillState')}</th>
                      <th>{t('skillUploadedBy')}</th>
                      <th>{t('skillSize')}</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {skill.versions.map((version) => (
                      <VersionRow
                        key={version.version}
                        skill={skill}
                        version={version}
                        user={user}
                        busy={busy}
                        onPreview={() =>
                          void openPreview(
                            skill.skill_id,
                            version.version,
                          )
                        }
                        onApprove={(approved) =>
                          void run(
                            `approve:${skill.skill_id}:${version.version}`,
                            () =>
                              api.approveSkill(
                                skill.skill_id,
                                version.version,
                                approved,
                              ),
                            approved
                              ? t('skillApproved')
                              : t('skillRejected'),
                          )
                        }
                        onActivate={() =>
                          void run(
                            `activate:${skill.skill_id}:${version.version}`,
                            () =>
                              api.activateSkill(
                                skill.skill_id,
                                version.version,
                              ),
                            t('skillActivated'),
                          )
                        }
                      />
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          );
        })
      )}

      {preview && (
        <div
          className="modal-backdrop"
          role="presentation"
          onMouseDown={() => setPreview(null)}
        >
          <div
            className="modal skill-preview"
            role="dialog"
            aria-modal="true"
            aria-label={preview.skill_id}
            onMouseDown={(event) => event.stopPropagation()}
          >
            <div className="skill-head">
              <div>
                <strong>
                  {preview.skill_id}@{preview.version}
                </strong>
                <p className="hint mono">{preview.sha256}</p>
              </div>
              <button
                className="btn small ghost"
                onClick={() => setPreview(null)}
              >
                {t('skillClose')}
              </button>
            </div>
            <ul className="hint">
              {preview.files.map((file) => (
                <li key={file.path}>
                  <span className="mono">{file.path}</span> ·{' '}
                  {formatBytes(file.size)}
                </li>
              ))}
            </ul>
            <pre className="skill-md">{preview.skill_md}</pre>
          </div>
        </div>
      )}

      <ConfirmDialog
        open={confirm !== null}
        title={
          confirm?.kind === 'delete'
            ? t('skillConfirmDeleteTitle')
            : t('skillConfirmDisableTitle')
        }
        message={
          confirm?.kind === 'delete'
            ? t('skillConfirmDeleteMessage')
            : t('skillConfirmDisableMessage')
        }
        confirmLabel={
          confirm?.kind === 'delete'
            ? t('skillDelete')
            : t('skillDisable')
        }
        danger={confirm?.kind === 'delete'}
        onCancel={() => setConfirm(null)}
        onConfirm={() => void confirmAction()}
      />
    </section>
  );
}

function VersionRow({
  skill,
  version,
  user,
  busy,
  onPreview,
  onApprove,
  onActivate,
}: {
  skill: SkillRow;
  version: SkillVersion;
  user: AdminUser;
  busy: string;
  onPreview: () => void;
  onApprove: (approved: boolean) => void;
  onActivate: () => void;
}) {
  const { t } = useAdminI18n();
  const actions = skillActions(user.role, user.username, version);
  const key = `${skill.skill_id}:${version.version}`;
  const selfUploaded = version.uploaded_by === user.username;
  return (
    <tr>
      <td className="mono">{version.version}</td>
      <td>
        <span className={`pill ${approvalClass(version.approval_status)}`}>
          {t(
            `skillApproval${capitalize(version.approval_status)}`,
          )}
        </span>
      </td>
      <td>
        <span className={`pill ${stateClass(version.state)}`}>
          {t(`skillState${capitalize(version.state)}`)}
        </span>
      </td>
      <td>{version.uploaded_by || '—'}</td>
      <td>{formatBytes(version.size_bytes)}</td>
      <td>
        <div className="row-actions">
          <button className="btn small ghost" onClick={onPreview}>
            {t('skillPreview')}
          </button>
          {actions.canApprove && (
            <>
              <button
                className="btn small primary"
                disabled={busy === `approve:${key}`}
                onClick={() => onApprove(true)}
              >
                {t('skillApprove')}
              </button>
              <button
                className="btn small danger"
                disabled={busy === `approve:${key}`}
                onClick={() => onApprove(false)}
              >
                {t('skillReject')}
              </button>
            </>
          )}
          {!actions.canApprove &&
            selfUploaded &&
            version.approval_status === 'pending' && (
              <span className="hint" title={t('skillSelfApproval')}>
                {t('skillSelfApproval')}
              </span>
            )}
          {actions.canActivate && (
            <button
              className="btn small primary"
              disabled={busy === `activate:${key}`}
              onClick={onActivate}
            >
              {t('skillActivate')}
            </button>
          )}
        </div>
      </td>
    </tr>
  );
}

function capitalize(value: string): string {
  return value ? value[0].toUpperCase() + value.slice(1) : '';
}

function statusClass(status: string): string {
  if (status === 'active') return 'ok';
  if (status === 'deleted') return 'bad';
  return 'warn';
}

function approvalClass(status: string): string {
  if (status === 'approved') return 'ok';
  if (status === 'rejected') return 'bad';
  return 'warn';
}

function stateClass(state: string): string {
  return state === 'active' ? 'ok' : '';
}
