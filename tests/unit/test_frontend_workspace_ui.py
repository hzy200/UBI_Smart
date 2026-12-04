"""前端构建产物包含工作区注册表流程（M5）。

这是构建产物守卫：改了 `frontend/src` 却忘记重新生成 `static/app.js`
时，界面不会静默退回旧版本。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "ubismart" / "web" / "static"


def test_app_js_contains_workspace_flow() -> None:
    """构建产物的 app.js 必须包含工作区注册/导入/回滚与会话等关键符号。"""
    text = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "loadProjects",
        "registerHostWorkspace",
        "importLocalProject",
        "uploadProject",
        "pollProjectJob",
        "rollbackRevision",
        "pinRevision",
        "pruneRevisions",
        "cancelProjectJob",
        "onProjectDrop",
        "releaseLease",
        "purgeMaintenance",
        "restoreRevision",
        "projectProgressText",
        "projectBarStyle",
        "XMLHttpRequest",
        "_boundProjectId",
        "copyTranscriptMessage",
        "upsertToolMessage",
        "dedupeAssistantMessages",
        "tokenBuffers",
        "sessionWorkspaceLabel",
        "messageLabel",
        "markFinalAnswer",
        "_canToggle",
        "_processCollapsed",
        "sessionCreateMissingProject",
        "sessionCreateProjectHint",
        "saveTranscript",
        "restoreTranscript",
        "moveFinalAnswerLast",
        "loadRuntimeConfig",
        "validateRuntimeConfig",
        "config.invalid",
        "apiUrl",
        "checkVersion",
        "compareSemver",
        "min_frontend_version",
        "X-Frontend-Version",
        "version.frontend_too_old",
        "refreshPromise",
        "codingagent:auth-required",
        "bff-cookie",
        "X-CSRF-Token",
        "startLogin",
        "logout",
        "withCredentials",
        "ProblemError",
        "request_id=",
        "idleTimeoutMs",
        "SseIdleError",
        "Idempotency-Key",
        "installDesktopBridgeGuard",
        "window.top !== window",
    ):
        assert marker in text, marker


def test_index_contains_registry_section() -> None:
    """index.html 含项目注册表/导入/上传/登录等交互区块与 i18n 键。"""
    text = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "i18n.settings.projectRegistry" in text
    assert "capabilities.workspace_registry" in text
    assert "i18n.settings.importToWsl" in text
    assert "i18n.settings.addHostWorkspace" in text
    assert "i18n.settings.uploadProject" in text
    assert "i18n.settings.cancelJob" in text
    assert "onProjectDrop" in text
    assert "i18n.settings.releaseLease" in text
    assert "i18n.settings.purgeMaintenance" in text
    assert "i18n.settings.restoreArchive" in text
    assert ':aria-label="i18n.sidebar.chooseProject"' in text
    assert ':aria-label="i18n.settings.archiveAria"' in text
    assert 'class="progress-bar"' in text
    assert 'x-text="projectProgressText"' in text
    assert 'class="msg-copy"' in text
    assert 'class="inline-tool"' in text
    assert 'data-op="copy"' in text
    assert "consent-card" in text
    assert 'class="session-group-block"' in text
    assert 'class="msg-badge"' in text
    assert 'id="boot"' in text
    assert 'id="config-error"' in text
    assert "configError" in text
    assert "bootVisible" in text
    assert 'id="version-error"' in text
    assert "versionError" in text
    assert "loginVisible" in text
    assert "authBffVisible" in text
    assert "startLogin" in text
    assert "logout" in text
    assert "authModeText" in text


def test_style_has_narrow_layout_and_focus() -> None:
    """样式含窄屏断点、键盘焦点可见与减少动画的适配。"""
    text = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "@media (max-width: 760px)" in text
    assert "focus-visible" in text
    assert "prefers-reduced-motion" in text


def test_layout_can_shrink_so_composer_stays_visible() -> None:
    """长对话时 transcript 自己滚动，不能把输入区挤出视口。"""
    text = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "#app-root" in text
    assert "min-height: 0" in text
    assert "overflow-y: auto" in text
    assert "pointer-events: none" in text


def test_ide_shell_and_command_palette_are_guarded() -> None:
    """IDE 外壳（活动栏/状态栏/分栏）与命令面板的前后端/CSS 标记都在。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        'class="activitybar"',
        'class="statusbar"',
        'command-modal',
        'x-ref="commandInput"',
        ':style="layoutStyle"',
        'data-side="sidebar"',
        'data-side="inspector"',
        "viewClasses.sessions",
        "currentSessionTitle",
        "toggleSidebar",
        "toggleInspector",
        "activity-dot",
        "filesDirty",
        "tasksDirty",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "initLayout",
        "setView",
        "toggleSidebar",
        "toggleInspector",
        "filteredCommands",
        "runCommand",
        "layoutStyle",
        "filesDirty",
        "tasksDirty",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (".activitybar", ".statusbar", ".command-box", ".splitter"):
        assert marker in css, marker


def test_m3_workspace_features_are_guarded() -> None:
    """M3 文件/差异标签、通知面板与时间线等标记仍在产物中。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "mainTabFlags.file",
        "mainTabFlags.diff",
        "diffRowsData",
        "fileView._html",
        "notification-panel",
        "hasUnreadNotifications",
        "tabClasses.timeline",
        "timeline-item",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "diffRows",
        "highlightCode",
        "onCommandQuery",
        "searchFiles",
        "fileSearchResults",
        "pushNotification",
        "pushTimeline",
        "notifications",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (".editor-code", ".diff-add", ".notification-panel", ".timeline-item"):
        assert marker in css, marker


def test_m4_conversation_and_tools_are_guarded() -> None:
    """M4 消息搜索/编辑/重生成、工具过滤与用量展示等标记仍在。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "messageSearchOpen",
        "data-message-id",
        'data-op="edit"',
        "regenerate",
        "openMessageSearch",
        "jump-latest",
        "filteredToolResults",
        "toolFilterClasses",
        "tool-detail",
        "filteredTreeResults",
        "openFileInVscode",
        "usageLabel",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "searchMessages",
        "editMessage",
        "regenerate",
        "onTranscriptScroll",
        "filteredTools",
        "refreshToolDetail",
        "filteredTreeRows",
        "openFileInVscode",
        "usageText",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (".main-search", ".jump-latest", ".msg-hit", ".tool-detail", ".tree-copy"):
        assert marker in css, marker


def test_m5_windowing_and_a11y_are_guarded() -> None:
    """M5 虚拟滚动、ARIA 属性与前端测试文件都在，守卫可访问性。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "virtualMessageResults",
        "virtualTop",
        "virtualBottom",
        "virtual-spacer",
        "transcriptClassValue",
        'aria-selected',
        'aria-pressed',
        'aria-activedescendant',
        'role="status"',
        'aria-controls="sidebar-panel"',
        'aria-controls="inspector-panel"',
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "virtualMessages",
        "computeVirtualRange",
        "scheduleVirtualRange",
        "recomputeVirtualRange",
        "onMessageMeasured",
        "messageHeights",
        "diffRowsFromText",
        "parseCommandQuery",
        "includesQuery",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".virtual-spacer" in css
    assert ".transcript.is-virtual" in css

    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    assert (frontend / "test.mjs").is_file()
    assert (frontend / "tests" / "diff.test.ts").is_file()
    assert (frontend / "tests" / "search.test.ts").is_file()
    assert (frontend / "tests" / "virtual.test.ts").is_file()


def test_m6_editor_tabs_tree_and_problems_are_guarded() -> None:
    """M6 编辑器标签、文件树与 Problems 面板的标记仍在。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "editorTabs",
        'data-action="editor-tab"',
        'data-op="activate"',
        'data-op="close"',
        "refreshTree",
        "filteredTreeResults",
        "problem-card",
        "activity-badge",
        "i-alert",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "editorTabs",
        "activateEditorTab",
        "closeEditorTab",
        "openDiffTab",
        "refreshTree",
        "treeVisibleRows",
        "toggleTreeDir",
        "addProblem",
        "clearProblemsByKind",
        "treeLoadingMap",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (".activity-badge", ".problem-card", ".problem-detail"):
        assert marker in css, marker


def test_m7_session_management_is_guarded() -> None:
    """M7 会话过滤/置顶/归档/标签/分组/补丁下载的标记仍在。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "sessionFilter",
        "session-filters",
        'data-op="pin"',
        'data-op="archive"',
        'data-op="tags"',
        "session-pin",
        "session-folder",
        "session-children",
        "session-more",
        "downloadCurrentPatch",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "updateSessionMeta",
        "toggleSessionPin",
        "toggleSessionArchive",
        "editSessionTags",
        "sessionFilterClass",
        "archived=false",
        "archived=true",
        "loadMoreSessions",
        "downloadSessionPatch",
        "toggleSessionGroup",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (
        ".session-filters",
        ".session-pin",
        ".session-tag",
        ".session-more",
        ".session-folder",
        ".session-children",
    ):
        assert marker in css, marker


def test_batch2_diff_quickopen_and_jump_are_guarded() -> None:
    """分屏差异、Quick Open、跳转行与无障碍 skip-link 等标记仍在。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "diffRowsData",
        "splitDiffRowsData",
        "diffViewFlags",
        "editor-gutter",
        "fileView._lineNumbers",
        "goToFileLine",
        "command-group",
        "command-shortcut",
        "skip-link",
        'id="main"',
        'aria-busy="busy"',
        "openNotification",
        "onProblemClick",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "splitDiffRows",
        "wordDiffMarkers",
        "rebuildDiffRows",
        "goToFileLine",
        "openQuickOpen",
        "quick-open",
        "parseCommandQuery",
        "fuzzyScore",
        "recentCommands",
        "loadNotifications",
        "persistNotifications",
        "openNotification",
        "onProblemClick",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (
        ".editor-gutter",
        ".diff-split",
        ".diff-word",
        ".command-group",
        ".command-shortcut",
        ".skip-link",
        ".problem-clickable",
    ):
        assert marker in css, marker


def test_stage3_session_store_is_guarded() -> None:
    """阶段 3：按 threadId 复用视图、LRU 上限与不重置缓存视图。"""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "sessionViews",
        "activateSessionView",
        "disposeSessionView",
        "resetSessionViews",
        "pruneSessionViews",
        "lastActiveAt",
        "loaded: false",
    ):
        assert marker in app, marker

    interaction = (
        ROOT
        / "src"
        / "ubismart"
        / "web"
        / "frontend"
        / "tests"
        / "dom"
        / "interaction.test.ts"
    ).read_text(encoding="utf-8")
    for marker in (
        "SessionStore 复用视图",
        "SessionStore 限制保留",
        "重复打开会话不重置",
        "旧视图保持运行状态",
    ):
        assert marker in interaction, marker


def test_stage5_live_split_panes_are_guarded() -> None:
    """阶段 5：分屏绑定真实 SessionView，可独立接收事件与发送。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        'class="split-pane"',
        "splitPaneMessages",
        "splitStatusText",
        "splitApproval",
        'data-action="split-approval"',
        "split-reject-all",
        "splitInput",
        "sendSplit",
        "splitSendDisabled",
        'class="split-composer"',
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "ensureSessionView",
        "sendToView",
        "splitView",
        "splitPaneMessages",
        "splitSendDisabled",
        "decideSplit",
        "sendSplit",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (".split-composer", ".split-tool"):
        assert marker in css, marker

    interaction = (
        ROOT
        / "src"
        / "ubismart"
        / "web"
        / "frontend"
        / "tests"
        / "dom"
        / "interaction.test.ts"
    ).read_text(encoding="utf-8")
    for marker in ("实时分屏", "分屏实时更新", "分屏发送"):
        assert marker in interaction, marker


def test_stage4_background_streams_are_guarded() -> None:
    """阶段 4：每会话流绑定、后台事件隔离、未读与 abort。"""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "_isBackgroundApply",
        "withView",
        "AbortController",
        "view._abort",
        "scheduleReconnect(view",
        "consume(response, view",
        "applyEvent(view, event)",
    ):
        assert marker in app, marker

    interaction = (
        ROOT
        / "src"
        / "ubismart"
        / "web"
        / "frontend"
        / "tests"
        / "dom"
        / "interaction.test.ts"
    ).read_text(encoding="utf-8")
    for marker in (
        "忙时仍可切换",
        "后台 SSE 事件写入所属视图",
        "后台完成会标记未读",
    ):
        assert marker in interaction, marker


def test_stage1_session_view_facade_is_guarded() -> None:
    """阶段 1：会话状态归属 activeView，事件入口为 applyEvent。"""
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "activeView",
        "createSessionView",
        "activateSessionView",
        "applyEvent",
        "SESSION_VIEW_FIELDS",
        "toolStoreKey",
    ):
        assert marker in app, marker

    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    assert (frontend / "src" / "state" / "session-view.ts").is_file()
    assert (frontend / "src" / "features" / "session-view.ts").is_file()
    interaction = (
        frontend / "tests" / "dom" / "interaction.test.ts"
    ).read_text(encoding="utf-8")
    assert "按会话视图隔离状态" in interaction
    assert "applyEvent(viewA" in interaction


def test_image_preview_and_split_session_are_guarded() -> None:
    """图片预览与只读会话分屏。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        'class="image-preview"',
        "fileView.data_url",
        "fileView._isImage",
        "fileView._imageNote",
        'class="split-pane"',
        "splitPaneMessages",
        "splitTitle",
        "splitInput",
        "sendSplit",
        'data-op="split"',
        "openSplitInMain",
        "closeSplit",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "openSplitSession",
        "sendToView",
        "splitEmpty",
        "_isImage",
        "image_too_large",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (".image-preview", ".split-pane", ".split-msg"):
        assert marker in css, marker

    browse = (
        ROOT / "src" / "ubismart" / "workspace" / "browse.py"
    ).read_text(encoding="utf-8")
    assert "MAX_IMAGE_BYTES" in browse
    assert "data_url" in browse
    tests = (ROOT / "tests" / "unit" / "test_browse.py").read_text(
        encoding="utf-8"
    )
    assert "test_read_file_embeds_small_images" in tests


def test_jsdom_covers_approval_and_layout_resize() -> None:
    """审批流程与侧栏/检查器拖拽必须留在 jsdom 交互测试里。"""
    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    text = (
        frontend / "tests" / "dom" / "interaction.test.ts"
    ).read_text(encoding="utf-8")
    for marker in (
        "approval_requested",
        'data-allow="true"',
        "全部拒绝",
        "pointerdown",
        "pointermove",
        "pointerup",
        ".splitter-left",
        ".splitter-right",
        "codingagent.layout",
    ):
        assert marker in text, marker


def test_m13_theme_contrast_accent_and_code_are_guarded() -> None:
    """高对比度、强调色与代码字号/行高。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        'x-model="contrast"',
        'x-model="accent"',
        'x-model="codeFontSize"',
        'x-model="codeLineHeight"',
        'value="high"',
        'value="violet"',
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "ACCENT_PRESETS",
        "accentColor",
        "themeBodyClasses",
        "normalizeChoice",
        "--accent",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (
        "--code-size",
        "--code-line-height",
        "body.contrast-high",
        "body.code-large",
        "body.code-lh-relaxed",
    ):
        assert marker in css, marker

    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    assert (frontend / "src" / "ui" / "theme.ts").is_file()
    assert (frontend / "tests" / "theme.test.ts").is_file()


def test_m12_settings_search_skeleton_and_error_banner_are_guarded() -> None:
    """设置搜索、加载骨架与全局错误横幅。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        'class="settings-search"',
        "settingsQuery",
        "settingsSearchLabel",
        "settingsNoResults",
        "settingsViewVisible",
        'class="skeleton skeleton-row"',
        'class="editor-skeleton"',
        'class="error-banner"',
        "retryLastError",
        "dismissError",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "matchesSettingsQuery",
        "settingsVisibility",
        "reportError",
        "retryLastError",
        "sessionsSkeletonVisible",
        "treeSkeletonVisible",
        "settingsViewVisible",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (".skeleton", ".settings-search", ".error-banner"):
        assert marker in css, marker

    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    assert (frontend / "src" / "ui" / "settings.ts").is_file()
    assert (frontend / "src" / "features" / "errors.ts").is_file()
    assert (frontend / "tests" / "settings.test.ts").is_file()


def test_visual_polish_round_is_guarded() -> None:
    """Markdown/代码块、文件树图标、按钮层级、Toast、会话卡与可拖拽分屏。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "tree-icon",
        "tree-guide",
        "toast-stack",
        "toast-progress",
        "splitter-split",
        "tab-dirty",
        "splitPaneClass",
        "mainPaneClass",
        "focusPaneMain",
        "focusPaneSplit",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "fileIcon",
        "treeGuides",
        "code-block-head",
        "toasts",
        "_toastSeq",
        "splitWidth",
        "focusPaneSplit",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (
        ".code-block",
        ".code-block-head",
        ".tree-guide",
        ".tree-icon",
        "button.ghost",
        ".toast-stack",
        ".toast-error",
        ".problem-group-count",
        ".splitter-split",
        ".pane-active",
    ):
        assert marker in css, marker

    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    assert (frontend / "src" / "ui" / "file-icons.ts").is_file()
    assert (frontend / "tests" / "file-icons.test.ts").is_file()


def test_m11_tool_output_paging_and_memo_are_guarded() -> None:
    """大工具输出分页与派生列表缓存。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "m._outputText",
        "m._outputMore",
        'data-op="more-output"',
        "more-tool-preview",
        "t._previewText",
        'class="output-actions"',
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "outputPage",
        "memoize",
        "filteredToolsSlot",
        "virtualMessagesSlot",
        "clearDerivedCaches",
        "moreToolOutput",
        "moreToolPreview",
        "_outputLimit",
        "_previewLimit",
    ):
        assert marker in app, marker

    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    assert (frontend / "src" / "ui" / "output.ts").is_file()
    assert (frontend / "src" / "ui" / "memo.ts").is_file()
    assert (frontend / "tests" / "output.test.ts").is_file()
    assert (frontend / "tests" / "memo.test.ts").is_file()


def test_m10_keyboard_nav_and_live_region_are_guarded() -> None:
    """文件树/主区标签键盘导航与独立阶段播报区。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        'role="tree"',
        'role="treeitem"',
        ":aria-level",
        ":aria-expanded",
        ":tabindex=\"entry._tabindex\"",
        'aria-label="文件树"',
        "onTreeKeydown",
        "onMainTabKeydown",
        ":tabindex=\"chatTabIndex\"",
        ":tabindex=\"tab._tabindex\"",
        'class="sr-only live-region"',
        'aria-live="off"',
        "liveAnnouncement",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "onTreeKeydown",
        "focusTreeRow",
        "onTreeFocus",
        "onMainTabKeydown",
        "chatTabIndex",
        "announce",
        "liveAnnouncement",
    ):
        assert marker in app, marker


def test_m9_session_unread_preview_and_batch_are_guarded() -> None:
    """会话未读、最后消息摘要、批量操作与 0008 迁移。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        "session-check",
        "session-unread-dot",
        "session-title",
        "session-time",
        "session-batch",
        "sessionSelectionText",
        'data-op="unread"',
        'data-action="session-select"',
        'data-action="session-batch"',
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "sessionPreviewText",
        "sessionMetaText",
        "_tooltip",
        "_relative",
        "toggleSessionSelected",
        "batchSessionAction",
        "markSessionRead",
        "setSessionUnread",
        "_unreadLabel",
        "_selectTitle",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (
        ".session-unread-dot",
        ".session-preview",
        ".session-batch",
        ".session-check",
        ".session-title",
        ".session-time",
    ):
        assert marker in css, marker

    root = ROOT / "src" / "ubismart"
    schema = (root / "control" / "schema.py").read_text(encoding="utf-8")
    assert "unread" in schema
    assert "last_message" in schema
    migration = (
        root
        / "control"
        / "migrations"
        / "versions"
        / "0008_session_unread_preview.py"
    )
    assert migration.is_file()
    store = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((root / "control" / "store").glob("*.py"))
    )
    assert '"unread"' in store
    assert '"last_message"' in store

    frontend = root / "web" / "frontend"
    assert (frontend / "tests" / "sessions.test.ts").is_file()


def test_m8_git_problems_incremental_and_focus_are_guarded() -> None:
    """文件树 Git 标记、Problems 聚合、增量 Markdown、焦点陷阱与 jsdom 交互测试。"""
    import json

    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for marker in (
        'class="tree-git"',
        'x-show="entry._git"',
        "treeGitState",
        "problemGroups",
        "problem-group-head",
        'data-action="problem-group"',
        "problem-group-count",
        "commandActiveDescendant",
        "hasApprovals",
        "inspectorVisible",
        "_toolCallsText",
    ):
        assert marker in html, marker

    app = (STATIC / "app.js").read_text(encoding="utf-8")
    for marker in (
        "loadGitStatus",
        "markTreeGitDirty",
        "buildGitStatusMap",
        "gitTreeFields",
        "groupProblems",
        "toggleProblemGroup",
        "problemExpanded",
        "renderMarkdownIncremental",
        "markdownCaches",
        "trapModalFocus",
        "focusModal",
        "restoreModalFocus",
        "computeTabTarget",
    ):
        assert marker in app, marker

    css = (STATIC / "style.css").read_text(encoding="utf-8")
    for marker in (
        ".tree-git",
        ".git-m",
        ".problem-group",
        ".problem-group-head",
        ".msg-collapsed-line",
        "min(92%, 76ch)",
    ):
        assert marker in css, marker

    frontend = ROOT / "src" / "ubismart" / "web" / "frontend"
    for relative in (
        "tests/git.test.ts",
        "tests/problems.test.ts",
        "tests/markdown.test.ts",
        "tests/focus.test.ts",
        "tests/dom/harness.ts",
        "tests/dom/interaction.test.ts",
        "test-dom.mjs",
    ):
        assert (frontend / relative).is_file(), relative

    package = json.loads(
        (frontend / "package.json").read_text(encoding="utf-8")
    )
    assert "jsdom" in package["devDependencies"]
    assert "test-dom.mjs" in package["scripts"]["test"]


def test_csp_build_has_no_unsafe_eval_expressions() -> None:
    """TD-016：模板必须保持 Alpine CSP 构建可用的表达式子集。"""
    import re

    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'x-data="agentApp"' in html
    assert "/static/vendor/alpine-csp.min.js" in html
    assert "/static/vendor/alpine.min.js" not in html
    attrs = re.findall(
        r'\s(@[a-z.:-]+|x-[a-z-]+|:[a-z-]+)="([^"]*)"', html
    )
    incompatible = []
    for name, expr in attrs:
        text = expr.strip()
        if not text:
            continue
        if re.search(
            r"(\s=\s|===|!==|==|!=|\|\||&&|[?:]|\.\.\.|\{|\}|;|=>"
            r"|!(?!=)|[<>]|\+)",
            text,
        ) or re.search(r"\b[A-Za-z_$][\w$]*\s*\([^)]*[^\s)]", text):
            incompatible.append((name, text))
    assert not incompatible, (
        "CSP 不兼容表达式：" + repr(incompatible[:5])
    )


def test_admin_bundle_is_built_as_standalone_spa() -> None:
    """管理端是独立静态入口，不能依赖服务端模板或内联脚本。"""
    page = STATIC / "admin" / "index.html"
    assert page.is_file(), "缺少 static/admin/index.html；请运行 node esbuild.mjs"
    html = page.read_text(encoding="utf-8")
    assert "/static/admin/app.js" in html
    assert "/static/admin/app.css" in html
    assert "unsafe-eval" not in html
    assert (STATIC / "admin" / "app.js").is_file()
    assert (STATIC / "admin" / "app.css").is_file()
