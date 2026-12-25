"""Contract checks for GAP-CODE-09 / GAP-A11Y-02 React accessibility work.

These are pure source-scan tests (no browser); behaviour of the pure caret
helpers lives in frontend/src/selection.ts and is reviewed through its exported
API here and exercised in the browser acceptance specs.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "frontend" / "src"
APP = SRC / "App.tsx"
STYLES = SRC / "styles.css"
SELECTION = SRC / "selection.ts"
MODAL = SRC / "components" / "Modal.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _source_files() -> list[Path]:
    return sorted(
        p for p in SRC.rglob("*") if p.suffix in (".ts", ".tsx")
    )


def test_no_native_confirm_or_prompt_in_react_sources():
    call_re = re.compile(r"(?<![\w.])(?:window\.)?(confirm|prompt)\s*\(")
    offenders = []
    for path in _source_files():
        text = _read(path)
        for match in call_re.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            offenders.append(f"{path.name}:{line}: {match.group(0)}")
    assert not offenders, "native confirm/prompt found: " + "; ".join(offenders)


def test_selection_module_exposes_pure_caret_helpers():
    assert SELECTION.is_file(), "frontend/src/selection.ts is missing"
    text = _read(SELECTION)
    for name in (
        "moveCaret",
        "moveBy",
        "wordBoundary",
        "lineBounds",
        "lineBoundary",
        "pageBoundary",
        "selectionFromCaret",
        "previewSelection",
        "buildAnnouncement",
        "CARET_MODE_INSTRUCTIONS",
    ):
        assert re.search(rf"export\s+(?:function|const)\s+{name}\b", text), name
    assert "Intl.Segmenter" in text or "WORD_CHAR" in text
    assert "\\r" in text and "\\n" in text  # CRLF-aware line handling


def test_modal_module_exists_and_app_no_longer_defines_local_modal():
    assert MODAL.is_file(), "frontend/src/components/Modal.tsx is missing"
    modal = _read(MODAL)
    for name in ("Modal", "ConfirmDialog", "PromptDialog", "useFocusTrap"):
        assert re.search(rf"export\s+(?:function|const)\s+{name}\b", modal), name
    for needle in (
        "role={role}",
        'role = "dialog"',
        "aria-modal",
        "aria-labelledby",
        'event.key === "Escape"',
        'event.key !== "Tab"',
        "previous.focus()",
        "alertdialog",
    ):
        assert needle in modal, needle
    app = _read(APP)
    assert re.search(
        r'import\s*\{[^}]*\bModal\b[^}]*\}\s*from\s*"\./components/Modal"', app)
    assert "function Modal(" not in app
    assert "ConfirmDialog" in app and "PromptDialog" in app


def test_keyboard_caret_mode_wired_into_source_reader():
    app = _read(APP)
    # Reader semantics
    assert 'role="textbox"' in app
    assert 'aria-readonly="true"' in app
    assert 'aria-multiline="true"' in app
    assert 'aria-describedby="reader-kbd-help"' in app
    # Keyboard handlers cover navigation and coding
    for key in ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
                "Home", "End", "PageUp", "PageDown", "Escape"):
        assert f'case "{key}"' in app, key
    assert "enterCaretMode" in app
    assert "pageBoundary(" in app and "wordBoundary(" in app
    assert "lineBoundary(" in app
    assert "selectionFromCaret(" in app
    assert "e.nativeEvent.isComposing" in app
    assert "kbd-selection" in app
    assert "kbd-caret" in app
    assert 'id="reader-live"' in app
    assert 'aria-live="polite"' in app
    assert 'role="status"' in app
    # Skip link and focus target for tab changes
    assert 'href="#main-content"' in app
    assert 'id="main-content"' in app
    assert "mainRef" in app


def test_annotation_textarea_has_accessible_label():
    app = _read(APP)
    idx = app.find("annotation-note")
    assert idx >= 0, "annotation note id/label missing"
    window = app[idx: idx + 800]
    assert ('aria-label="Annotation note"' in window
            or 'htmlFor="annotation-note"' in window)
    assert "<textarea" in window


def test_meters_have_progressbar_roles():
    app = _read(APP)
    assert 'role="progressbar"' in app
    assert "aria-valuenow" in app and "aria-valuemin" in app and "aria-valuemax" in app


def test_no_unguarded_smooth_scroll():
    for path in _source_files():
        text = _read(path)
        if re.search(r'behavior\s*:\s*"smooth"', text):
            assert "prefersReducedMotion" in text or "prefers-reduced-motion" in text, (
                f"unguarded smooth scroll in {path.name}")
    css = _read(STYLES)
    assert "prefers-reduced-motion" in css


def test_source_text_focus_is_visible():
    css = _read(STYLES)
    m = re.search(r"\.source-text:focus\s*\{([^}]*)\}", css, re.S)
    assert m, ".source-text:focus rule missing"
    body = m.group(1)
    assert "outline: none" not in body.replace("outline: none;", ""), body
    assert "outline:" in body, "focus ring must be visible on the reader"


def test_dialog_focus_traps_present_in_custom_panels():
    for name in ("CodebookIoDialog.tsx", "SurveyImportWizard.tsx"):
        text = _read(SRC / name)
        assert "useFocusTrap" in text, name
    codebook = _read(SRC / "CodebookPanel.tsx")
    assert 'e.key === "Escape"' in codebook
    assert 'e.key !== "Tab"' in codebook
    split = _read(SRC / "SplitCodeDialog.tsx")
    assert 'event.key === "Tab"' in split or 'e.key === "Tab"' in split or "Tab" in split
    assert 'aria-modal="true"' in split
    cases = _read(SRC / "CasesPanel.tsx")
    assert 'aria-modal="true"' in cases


def _function_slice(text: str, start_marker: str, end_marker: str) -> str:
    i = text.find(start_marker)
    assert i >= 0, f"marker not found: {start_marker}"
    j = text.find(end_marker, i + len(start_marker))
    assert j > i, f"end marker not found: {end_marker}"
    return text[i:j]


def test_ctrl_enter_shortcut_is_guarded_against_dialogs_ime_and_inputs():
    """Audit P1-1: global Ctrl/Cmd+Enter must not fire in dialogs or IME."""
    app = _read(APP)
    capture = _function_slice(app, "onKeyDownCapture={(e) => {", "<a className=\"skip-link\"")
    assert "isComposing" in capture
    assert "229" in capture
    assert 'closest("input, textarea, select' in capture or "closest(" in capture
    assert "anyModalOpen()" in capture
    assert "visibleModalOpen(document)" in app
    # New-code input Enter ignores IME composition.
    block = _function_slice(app, "placeholder=\"Type a new code name…\"", "/>")
    assert "isComposing" in block and "229" in block


def test_mouseup_selection_sync_is_guarded_and_directional():
    """Audit P1-2/P1-3: outside clicks keep selection; backward drags keep direction."""
    app = _read(APP)
    offs = _function_slice(app, "function selectionOffsets(", "function renderHighlighted(")
    assert "sel.anchorNode" in offs and "sel.focusNode" in offs
    assert "anchor" in offs and "focus" in offs
    sel = _function_slice(app, "const onSelectText = () => {", "const clearSelection = () => {")
    assert "if (!offs) return;" in sel
    assert "mouseSelectionRef.current = { anchor, focus }" in sel
    effect = _function_slice(app, "const handler = (event: MouseEvent | TouchEvent) => {", "const closeAddSource = () => {")
    assert "container.contains(node)" in effect
    assert "button, input, textarea, select" in effect
    enter = _function_slice(app, "const enterCaretMode = useCallback(", "useEffect(() => {")
    assert "mouseSelectionRef.current" in enter


def test_privacy_invalidation_clears_live_region_and_pending_announcements():
    """Audit P1-4: withdrawn text must not survive in #reader-live or timers."""
    app = _read(APP)
    inv = _function_slice(app, "const invalidatePrivacyRequests = useCallback(", "const fetchProject = useCallback(")
    assert "setLiveMessage(\"\")" in inv or "clearAnnouncements" in inv
    assert "liveTimerRef.current" in inv
    assert "pendingLiveRef.current" in inv
    assert "clearAnnouncements" in app
    assert "effectivePrivacyRevision" in app
    assert "activeSource?.source.item_id" in app


def test_focus_traps_handle_dialog_root_and_dialog_effects_do_not_steal_focus():
    """Audit P1-5: focus on the dialog root still wraps; no duplicate focus override."""
    modal = _read(MODAL)
    assert "items.includes(active)" in modal
    assert "event.isComposing" in modal
    io = _read(SRC / "CodebookIoDialog.tsx")
    assert "dialogRef.current?.focus()" not in io
    assert "useFocusTrap(dialogRef, true)" in io
    assert "isComposing" in io


def test_add_source_draft_is_guarded_against_backdrop_and_composing_escape():
    """Audit P1-6: dirty Add Source drafts are not silently discarded."""
    app = _read(APP)
    assert "requestCloseAddSource" in app
    assert "closeOnBackdrop={false}" in app
    assert "Discard source draft?" in app
    modal_use = _function_slice(app, "subtitle=\"Paste text or reference a local file. Sources stay in this local project.\"", "</Modal>")
    assert "onClose={requestCloseAddSource}" in modal_use
    assert "closeOnBackdrop={false}" in modal_use
    modal = _read(MODAL)
    esc = _function_slice(modal, "const onDocKeyDown = (event: KeyboardEvent) => {", "document.addEventListener(\"keydown\"")
    assert "isComposing" in esc and "229" in esc


def test_caret_navigation_scrolls_caret_into_view():
    """Audit P1-7: keyboard navigation must keep the caret visible."""
    app = _read(APP)
    eff = _function_slice(app, "// Keep the keyboard caret visible", "const closeAddSource = () => {")
    assert "kbd-caret" in eff
    assert "scrollIntoView" in eff
    assert 'block: "nearest"' in eff
    assert "requestAnimationFrame" in eff


def test_keyboard_direction_persists_across_blur_and_in_reader_click_clears():
    """Re-audit P1-1/P1-2: direction survives blur; in-reader collapse clears."""
    app = _read(APP)
    apply_fn = _function_slice(app, "const applyCaretState = useCallback(", "const enterCaretMode = useCallback(")
    assert "mouseSelectionRef.current = { anchor: next.anchor, focus: next.focus }" in apply_fn
    handler = _function_slice(app, "const handler = (event: MouseEvent | TouchEvent) => {", "document.addEventListener(\"mouseup\"")
    assert "sel.isCollapsed" in handler
    assert "setSelection(null)" in handler
    assert "setCaretMode(false)" in handler
    assert "mouseSelectionRef.current = null" in handler


def test_sticky_coding_bar_offset_for_caret_scrolling():
    """Re-audit P1-3: caret scroll keeps clear of the sticky code bar."""
    css = _read(STYLES)
    caret = re.search(r"\.kbd-caret\s*\{([^}]*)\}", css, re.S)
    assert caret and "scroll-margin-top" in caret.group(1)
    sel = re.search(r"\.kbd-selection\s*\{([^}]*)\}", css, re.S)
    assert sel and "scroll-margin-top" in sel.group(1)
    reader = re.search(r"\.reader-pane\s*\{([^}]*)\}", css, re.S)
    assert reader and "scroll-padding-top" in reader.group(1)


def test_add_source_cancel_and_session_guard():
    """Re-audit P1-4: Cancel confirms discard; delayed submit cannot clobber new draft."""
    app = _read(APP)
    modal_use = _function_slice(
        app,
        'subtitle="Paste text or reference a local file. Sources stay in this local project."',
        "</Modal>",
    )
    assert modal_use.count("onClick={requestCloseAddSource}") >= 2
    assert "onClick={closeAddSource}" not in modal_use
    create = _function_slice(app, "const createSource = (usePath: boolean) =>", "const requireFreshSelection = (): NonNullable<typeof selection> => {")
    assert "const session = addSourceSessionRef.current" in create
    assert "const submitted = usePath" in create
    assert create.count("session !== addSourceSessionRef.current") >= 2
    assert "const current = sourceFormRef.current;" in create
    assert "const unchanged = usePath" in create
    # Successful submit closes only this session and never calls the full reset.
    assert "addSourceSessionRef.current += 1" in create
    assert "setAddSourceOpen(false)" in create
    assert "closeAddSource()" not in create


def test_privacy_revision_closes_rename_and_delete_source_dialogs():
    """Re-audit P1-5: stale source names cannot survive in dialogs."""
    app = _read(APP)
    inv = _function_slice(app, "const invalidatePrivacyRequests = useCallback(", "const fetchProject = useCallback(")
    assert "setPromptDialog(null)" in inv
    assert "setConfirmDialog(null)" in inv
    rev = _function_slice(app, "setSplitCodeTarget(null);", "activeSource?.source.item_id")
    assert "setPromptDialog(null)" in rev
    assert "setConfirmDialog(null)" in rev


def test_split_privacy_and_codebook_ime_escapes_are_ignored():
    """Re-audit P1-6/P1-7: robust Split trap; composing keys never apply/close."""
    split = _read(SRC / "SplitCodeDialog.tsx")
    assert "e.isComposing" in split and "229" in split
    assert "e.shiftKey ? last : first" in split
    assert "!focusable.includes(active)" in split
    assert "dialogRef.current?.focus()" not in split
    codebook = _read(SRC / "CodebookPanel.tsx")
    esc = _function_slice(codebook, "const onKeyDown = (e: KeyboardEvent) => {", 'if (e.key === "Escape") {')
    assert "e.isComposing" in esc and "229" in esc
    rename = _function_slice(codebook, 'className="cb-rename"', "</input>") if "</input>" in codebook else ""
    # JSX input is self-closing; inspect the following chunk instead.
    idx = codebook.find('className="cb-rename"')
    chunk = codebook[idx: idx + 700]
    assert "isComposing" in chunk and "229" in chunk
    assert 'if (e.key === "Enter") { e.preventDefault(); commitRename(); }' in chunk


def test_privacy_panel_modal_does_not_reinitialize_focus_on_typing():
    """Re-audit P1-8: PanelModal effect uses a ref, not the inline onClose."""
    privacy = _read(SRC / "PrivacyPanel.tsx")
    assert "onCloseRef.current = onClose" in privacy
    assert "}, [onClose]);" not in privacy
    modal = _function_slice(privacy, "function PanelModal(", "return (")
    assert "onCloseRef.current()" in modal
    assert "isComposing" in modal


def test_coding_panel_shortcuts_are_guarded_and_selection_survives_outside_clicks():
    """Re-audit P1-9/P1-10: Coding workspace mirrors the Sources guards."""
    code = _read(SRC / "CodingPanel.tsx")
    key = _function_slice(code, "const onKey = (e: KeyboardEvent) => {", "document.addEventListener(\"keydown\", onKey)")
    assert "e.isComposing" in key and "229" in key
    assert 'target.tagName === "INPUT"' in key or "target.tagName" in key
    assert "visibleModalOpen(document)" in key
    invivo = _function_slice(code, 'placeholder="Type a new code name…"', "/>")
    assert "isComposing" in invivo and "229" in invivo
    mouse = _function_slice(code, "const handler = (event: MouseEvent | TouchEvent) => {", "document.addEventListener(\"mouseup\"")
    assert "container.contains(node)" in mouse
    assert "sel.isCollapsed" in mouse
    assert "setSelection(null)" in mouse
    assert "button, input, textarea, select" in mouse
    pre_idx = code.find("onMouseUp={onSelectText}")
    assert pre_idx > 0
    assert "isComposing" in code[pre_idx: pre_idx + 900]
    # onSelectText must no longer wipe selection on a collapsed range.
    sel_fn = _function_slice(code, "const onSelectText = useCallback(", "const clearSelection = useCallback(")
    assert "if (!offs) return;" in sel_fn
    assert "if (!full) return;" in sel_fn


def test_stale_selection_is_validated_before_coding_and_cleared_on_text_change():
    """Re-audit round 3 P1-1: refresh/coder-filter text changes drop stale spans."""
    app = _read(APP)
    guard = _function_slice(app, "const requireFreshSelection = (): NonNullable<typeof selection> => {", "const codeSelection = () =>")
    assert "sliceCp(full, selection.start, selection.end) !== selection.text" in guard
    assert "clearSelection()" in guard
    cs = _function_slice(app, "const codeSelection = () =>", "const addAnnotation = () =>")
    assert "requireFreshSelection();" in cs
    ann = _function_slice(app, "const addAnnotation = () =>", "const createCode = () =>")
    assert "requireFreshSelection();" in ann
    effect = _function_slice(app, "const id = activeSource?.source.item_id ?? \"\";", "const loadSourceDetail = async")
    assert "prev.text !== text" in effect
    assert "setSelection(null)" in effect and "setCaretMode(false)" in effect
    filt = app[app.find("coderFilterRef.current = next;"):]
    filt = filt[: filt.find("</select>")]
    assert "setActiveSource(detail);" in filt
    assert "clearSelection();" in filt

    code = _read(SRC / "CodingPanel.tsx")
    cguard = _function_slice(code, "const requireFreshSelection = () => {", "useEffect(() => {\n    if (!activeId) return;\n    const handler")
    assert "sliceCp(full, selection.start, selection.end) !== selection.text" in cguard
    assert "clearSelection()" in cguard
    assert "requireFreshSelection();" in _function_slice(code, "const assignSelection =", "const codeWholeSource =")
    assert "requireFreshSelection();" in _function_slice(code, "const createInVivo =", "const toggleFavorite =")
    assert "prev.text !== plain" in code and "readerTextRef" in code


def test_replacement_selection_sync_and_keyboard_collapse_clears():
    """Re-audit round 3 P1-2/P1-3: gutter releases sync; pending caret announcement cleared."""
    app = _read(APP)
    sel = _function_slice(app, "const onSelectText = () => {", "const clearSelection = () => {")
    assert "clearAnnouncements();" in sel
    handler = _function_slice(app, "const handler = (event: MouseEvent | TouchEvent) => {", "document.addEventListener(\"mouseup\"")
    assert "const inside = Boolean(node && container.contains(node));" in handler
    assert "const hasReaderSelection = Boolean(" in handler
    assert "if (!inside) {" in handler
    assert "if (hasReaderSelection) {" in handler
    assert "onSelectText();" in handler
    assert "sel && !sel.isCollapsed && sel.rangeCount" in handler
    assert "clearAnnouncements();" in handler
    pre = _function_slice(app, "onMouseUp={onSelectText}", "const state: CaretState")
    assert "onKeyUp={(e) => {" in pre
    assert "if (selection && nativeSelectionRef.current) {" in pre
    assert 'e.key === "Tab"' in pre
    assert 'e.key === "Escape" && selection' in pre
    assert "clearSelection();" in pre

    code = _read(SRC / "CodingPanel.tsx")
    chandler = _function_slice(code, "const handler = (event: MouseEvent | TouchEvent) => {", "document.addEventListener(\"mouseup\"")
    assert "const inside = Boolean(node && container.contains(node));" in chandler
    assert "const hasReaderSelection = Boolean(" in chandler
    assert "if (hasReaderSelection) {" in chandler
    assert "onSelectText();" in chandler
    assert "sel && !sel.isCollapsed && sel.rangeCount" in chandler
    cpre = _function_slice(code, "onMouseUp={onSelectText}", "{readerNodes}")
    assert "onKeyUp={(e) => {" in cpre
    assert 'e.key === "Escape" && selection' in cpre
    assert "clearSelection();" in cpre


def test_sticky_code_bar_offset_is_measured_dynamically():
    """Re-audit round 3 P1-4: caret scroll offset follows the real bar height."""
    app = _read(APP)
    assert "const codeBarRef = useRef<HTMLDivElement | null>(null);" in app
    assert 'className="code-bar card" ref={codeBarRef}' in app
    eff = _function_slice(app, "// Keep the keyboard caret visible", "const closeAddSource = () => {")
    assert "const bar = codeBarRef.current;" in eff
    assert "getBoundingClientRect().height" in eff
    assert "caretEl.style.scrollMarginTop" in eff
    assert "caretEl.style.scrollMarginBottom" in eff
    assert "scrollIntoView" in eff


def test_confirm_dialogs_are_cleared_and_guarded_on_privacy_change():
    """Re-audit round 3 P1-6: stale delete confirmations cannot target withdrawn items."""
    logbook = _read(SRC / "LogbookPanel.tsx")
    assert "const tokenAtOpen = privacyTokenRef.current;" in logbook
    assert "if (privacyTokenRef.current !== tokenAtOpen) return;" in logbook
    assert "privacyTokenRef.current = `${Math.max(privacyRevision, knownPrivacyRevision)}:${privacyEpoch}`;" in logbook
    assert "setConfirmDialog(null);" in logbook
    assert "}, [privacyRevision, knownPrivacyRevision, privacyEpoch]);" in logbook

    prompt = _read(SRC / "PromptChatPanel.tsx")
    assert "const privacyTokenRef = useRef(\"\");" in prompt
    assert prompt.count("const tokenAtOpen = privacyTokenRef.current;") >= 2
    assert prompt.count("if (privacyTokenRef.current !== tokenAtOpen) return;") >= 2
    peff = _function_slice(prompt, "if (privacyPrevRef.current === privacyRevision && !knownChanged && !epochChanged) return;", "setMessage(\"\");")
    assert "setConfirmDialog(null);" in peff
    assert "}, [privacyRevision, knownPrivacyRevision, privacyEpoch]);" in prompt

    reports = _read(SRC / "ReportsPanel.tsx")
    clr = _function_slice(reports, "const clearSensitiveLocal = useCallback(() => {", "const quarantineLocal = useCallback(")
    assert "setConfirmDialog(null);" in clr
    assert "const generationAtOpen = effectivePrivacyRef.current;" in reports
    assert "const tokenAtOpen = privacyTokenRef.current;" in reports
    assert "if (effectivePrivacyRef.current !== generationAtOpen" in reports
    assert "|| privacyTokenRef.current !== tokenAtOpen" in reports
    assert "|| localQuarantinedRef.current) return;" in reports
    assert "if (knownPrivacyRevision > effectivePrivacyRef.current) {" in reports
    effect = _function_slice(reports, "// Any project-level privacy change", "const loadDetail")
    assert "quarantineLocal();" in effect
    assert "prev.rev !== undefined && prev.rev !== privacyRevision" in effect
    assert "prev.known !== undefined && prev.known !== knownPrivacyRevision" in effect
    assert "prev.epoch !== undefined && prev.epoch !== privacyEpoch" in effect
    assert "[privacyRevision, knownPrivacyRevision, privacyEpoch, quarantineLocal, loadLists]" in effect


def test_modal_open_blocks_tab_focus_and_reader_shortcuts():
    """Re-audit round 3 P1-7: async source open cannot steal focus or code behind a dialog."""
    app = _read(APP)
    assert "function anyModalOpen(): boolean {" in app
    tab_eff = _function_slice(app, "prevTabRef.current = tab;", "}, [tab, announce]);")
    assert "if (anyModalOpen()) return;" in tab_eff
    assert "if (!anyModalOpen()) mainRef.current?.focus();" in tab_eff
    pre = _function_slice(app, "onKeyDown={(e) => {\n                          if (e.nativeEvent.isComposing", "const state: CaretState")
    assert "if (anyModalOpen()) return;" in pre

    code = _read(SRC / "CodingPanel.tsx")
    cpre = _function_slice(code, "onKeyDown={(e) => {\n                  if (e.nativeEvent.isComposing", "{readerNodes}")
    assert "visibleModalOpen(document)" in cpre
    # The modal check precedes the Escape / Ctrl+Enter actions.
    assert cpre.find("visibleModalOpen(document)") < cpre.find('e.key === "Escape"') < cpre.find("submitFromReader()")


def test_split_code_dialog_invalidates_preview_and_blocks_stale_submit():
    """Re-audit round 3 P1-8: drafts changed after preview cannot be submitted with stale targets."""
    split = _read(SRC / "SplitCodeDialog.tsx")
    assert "const [previewKey, setPreviewKey] = useState(\"\");" in split
    assert "const previewSeqRef = useRef(0);" in split
    inv = _function_slice(split, "const invalidatePreview = (notice: string | null = null) => {", "const setModeSafe =")
    assert "previewSeqRef.current += 1;" in inv
    assert "setPreview(null);" in inv
    assert "setAssignments({});" in inv
    assert "setStep(1);" in inv
    upd = _function_slice(split, "const updateDraft =", "const buildPayload =")
    assert "invalidatePreview();" in upd
    assert "setPreview(null);" not in upd
    assert "const payloadKey = (" in split
    apply = _function_slice(split, "const apply = async () => {", "const targetsForRow =")
    assert "payloadKey(currentPayload) !== previewKey" in apply
    assert "invalidatePreview(" in apply
    assert "new_codes: currentPayload.new_codes," in apply
    assert "mode: currentPayload.mode," in apply
    assert "default: currentPayload.default," in apply
    load = _function_slice(split, "const loadPreview = async", "const toggleTarget =")
    assert "const seq = ++previewSeqRef.current;" in load
    assert "if (seq !== previewSeqRef.current) return;" in load
    assert "setPreviewKey(requestKey);" in load
    bulk = _function_slice(split, "const assignAllLoaded =", "const apply =")
    assert "if (!preview || !target) return;" in bulk


def test_prompt_chat_ime_composition_never_sends_or_titles_new_session():
    """Re-audit round 3 P1-9: IME-confirmed Ctrl+Enter must not send/create a chat."""
    prompt = _read(SRC / "PromptChatPanel.tsx")
    assert "const composingRef = useRef(false);" in prompt
    assert "onCompositionStart={() => { composingRef.current = true; }}" in prompt
    assert "onCompositionEnd={() => { composingRef.current = false; }}" in prompt
    assert "if (composingRef.current) return;" in _function_slice(prompt, "const send = () => {", "void run(async () => {")
    ta = _function_slice(prompt, 'aria-label="Chat message"', "/>")
    assert "e.nativeEvent.isComposing || e.keyCode === 229" in ta
    assert "|| composingRef.current) return;" in ta
    assert "send();" in ta


def test_add_source_drafts_cleared_and_file_read_race_guarded():
    """Re-audit round 4 P1-1/P1-4: privacy drops preserved drafts; stale file reads ignored."""
    app = _read(APP)
    rev = _function_slice(app, "setSplitCodeTarget(null);", "activeSource?.source.item_id")
    assert "addSourceSessionRef.current += 1;" in rev
    assert "setAddSourceOpen(false);" in rev
    assert 'setNewSourceName("");' in rev
    assert 'setNewSourceText("");' in rev
    assert 'setImportPath("");' in rev
    assert "setSourceDraftStartedAt(null);" in rev
    assert "fileReadSeqRef.current += 1;" in rev
    assert "sourceFieldEditRef.current += 1;" in rev

    modal_use = _function_slice(app, 'subtitle="Paste text or reference a local file. Sources stay in this local project."', "</Modal>")
    assert "const readSeq = ++fileReadSeqRef.current;" in modal_use
    assert "const editAtStart = sourceFieldEditRef.current;" in modal_use
    assert "readSeq !== fileReadSeqRef.current" in modal_use
    assert "session !== addSourceSessionRef.current" in modal_use
    assert "editAtStart !== sourceFieldEditRef.current" in modal_use
    assert 'sourceFormRef.current.mode !== "text"' in modal_use
    assert modal_use.count("sourceFieldEditRef.current += 1") >= 5
    assert "setNewSourceName((prev) => (prev.trim()" in modal_use


def test_panel_privacy_props_wired_and_logbook_edit_reset():
    """Re-audit round 4 P1-2/P1-3: project-level revisions reach panels and clear forms."""
    app = _read(APP)
    lb = _function_slice(app, "<LogbookPanel", "/>")
    assert "knownPrivacyRevision={" in lb and "observedPrivacyRevision" in lb
    assert "privacyEpoch={privacyEpoch}" in lb
    pc = _function_slice(app, "<PromptChatPanel", "/>")
    assert "knownPrivacyRevision={" in pc and "observedPrivacyRevision" in pc
    assert "privacyEpoch={privacyEpoch}" in pc

    logbook = _read(SRC / "LogbookPanel.tsx")
    assert "knownPrivacyRevision?: number;" in logbook
    assert "privacyEpoch?: number;" in logbook
    assert "}, [privacyRevision, knownPrivacyRevision, privacyEpoch]);" in logbook
    track = _function_slice(logbook, "const prevPrivacyTrackRef = useRef<{", "const startEdit =")
    assert "prev.revision !== undefined && privacyRevision > prev.revision" in track
    assert "prev.known !== undefined && knownPrivacyRevision > prev.known" in track
    assert "prev.epoch !== undefined && prev.epoch !== privacyEpoch" in track
    assert "if (editingId) resetForm();" in track
    assert "if (draftDirtyRef.current) resetForm();" in track
    assert "setConfirmDialog(null);" in track

    prompt = _read(SRC / "PromptChatPanel.tsx")
    assert "knownPrivacyRevision?: number;" in prompt
    assert "privacyEpoch?: number;" in prompt
    assert "const knownChanged = prevKnownPropRef.current !== knownPrivacyRevision;" in prompt
    assert "const epochChanged = prevEpochPropRef.current !== privacyEpoch;" in prompt


def test_refresh_reloads_active_source_and_blocks_coding_while_pending():
    """Re-audit round 4 P1-5: top-bar Refresh refreshes reader; pending detail blocks submit."""
    app = _read(APP)
    refresh = _function_slice(app, "const refresh = useCallback(async () => {", "useEffect(() => {\n    void refresh();")
    assert "const activeId = activeSourceRef.current?.source.item_id;" in refresh
    assert "await reloadActiveSourceRef.current(activeId);" in refresh
    assert "pendingDetailRef.current += 1;" in app
    assert "reloadActiveSourceRef.current = async (id: string) => {" in app
    guard = _function_slice(app, "const requireFreshSelection = (): NonNullable<typeof selection> => {", "const codeSelection = () =>")
    assert "if (pendingDetailRef.current > 0 || projectRefreshRef.current > 0)" in guard
    filt = app[app.find("coderFilterRef.current = next;"):]
    filt = filt[: filt.find("</select>")]
    assert "pendingDetailRef.current += 1;" in filt
    assert "pendingDetailRef.current = Math.max(0, pendingDetailRef.current - 1);" in filt

    code = _read(SRC / "CodingPanel.tsx")
    assert "detailPendingRef.current += 1;" in code
    assert "detailPendingRef.current = Math.max(0, detailPendingRef.current - 1);" in code
    cguard = _function_slice(code, "const requireFreshDetail = () => {", "const activeCodeNamesAt =")
    assert "if (detailPendingRef.current > 0 || refreshing)" in cguard
    assert "if (detailStaleRef.current)" in cguard
    assert "requireFreshDetail();" in cguard


def test_cross_boundary_selection_offsets_clamp_and_clear_wholly_outside():
    """Re-audit round 4 P1-6: clamped reader intersection; wholly-outside drag clears stale selection."""
    app = _read(APP)
    offs = _function_slice(app, "function selectionOffsets(", "function renderHighlighted(")
    assert "const anchorInside = isInside(anchorNode);" in offs
    assert "const focusInside = isInside(focusNode);" in offs
    assert "if (!anchorInside && !focusInside) return null;" in offs
    assert "container.compareDocumentPosition(node)" in offs
    assert "Node.DOCUMENT_POSITION_FOLLOWING" in offs
    assert "r.setStart(container, 0);" in offs
    assert "return { start, end, anchor, focus };" in offs
    handler = _function_slice(app, "const handler = (event: MouseEvent | TouchEvent) => {", "document.addEventListener(\"mouseup\"")
    assert "clamped to the" in handler
    assert "else if (sel && !sel.isCollapsed && sel.rangeCount)" in handler
    assert "mouseSelectionRef.current = null;" in handler

    code = _read(SRC / "CodingPanel.tsx")
    coffs = _function_slice(code, "function selectionOffsets(", "function renderHighlighted(")
    assert "if (!anchorInside && !focusInside) return null;" in coffs
    assert "container.compareDocumentPosition(node)" in coffs
    assert "return { start, end, anchor, focus };" in coffs
    chandler = _function_slice(code, "const handler = (event: MouseEvent | TouchEvent) => {", "document.addEventListener(\"mouseup\"")
    assert "else if (sel && !sel.isCollapsed && sel.rangeCount)" in chandler
    assert "mouseSelectionRef.current = null;" in chandler


def test_tab_keyup_preserves_keyboard_selection_and_clear_cancels_announcements():
    """Re-audit round 4 P1-7: Tab return keeps caret selection; Clear flushes pending live text."""
    app = _read(APP)
    pre = _function_slice(app, "onMouseUp={onSelectText}", "const state: CaretState")
    assert 'if (e.key === "Tab") return;' in pre
    assert "if (selection && nativeSelectionRef.current) {" in pre
    clear = _function_slice(app, "const clearSelection = () => {", "const activeCodeNamesAt")
    assert "clearAnnouncements();" in clear
    assert "nativeSelectionRef.current = false;" in clear
    # Native-origin flag set on pointer selection and cleared by caret mode.
    sel = _function_slice(app, "const onSelectText = () => {", "const clearSelection = () => {")
    assert "nativeSelectionRef.current = true;" in sel
    assert "nativeSelectionRef.current = false;" in _function_slice(app, "const applyCaretState = useCallback(", "const enterCaretMode = useCallback(")

    code = _read(SRC / "CodingPanel.tsx")
    cpre = _function_slice(code, "onMouseUp={onSelectText}", "{readerNodes}")
    assert 'if (e.key === "Tab") return;' in cpre
    assert "if (selection && nativeSelectionRef.current) {" in cpre
    cclear = _function_slice(code, "const clearSelection = useCallback(() => {", "// A detail refresh whose plain text changed")
    assert "clearAnnouncements();" in cclear
    assert "nativeSelectionRef.current = false;" in cclear


def test_hidden_dialog_visibility_helper_used_by_guards():
    """Re-audit round 4 P1-8: hidden panel dialogs do not count as open modals."""
    helper = _read(SRC / "modalOpen.ts")
    assert "export function visibleModalOpen(" in helper
    assert "checkVisibility" in helper
    assert "style.display === \"none\"" in helper
    assert "style.visibility === \"hidden\"" in helper
    assert "(cur as Element & { hidden?: boolean }).hidden" in helper
    assert "cur = cur.parentElement;" in helper
    app = _read(APP)
    assert 'import { visibleModalOpen } from "./modalOpen";' in app
    assert "return visibleModalOpen(document);" in app
    assert "document.querySelector(\".modal-backdrop" not in app
    code = _read(SRC / "CodingPanel.tsx")
    assert 'import { visibleModalOpen } from "./modalOpen";' in code
    assert 'document.querySelector(".modal-backdrop' not in code
    assert code.count("visibleModalOpen(document)") >= 2


def test_coding_workspace_keyboard_caret_mode_ported():
    """Re-audit round 4 P1-9: Coding reader supports keyboard-only selection and coding."""
    code = _read(SRC / "CodingPanel.tsx")
    for name in ("CARET_MODE_INSTRUCTIONS", "buildAnnouncement", "lineBoundary",
                 "moveBy", "moveCaret", "pageBoundary", "selectionFromCaret",
                 "wordBoundary", "CaretState"):
        assert name in code, name
    assert 'role="textbox"' in code
    assert 'aria-readonly="true"' in code
    assert 'aria-multiline="true"' in code
    assert 'aria-describedby="coding-reader-kbd-help"' in code
    assert 'id="coding-reader-kbd-help"' in code
    assert 'id="coding-reader-live"' in code
    assert 'aria-live="polite"' in code
    assert "enterCaretMode" in code and "applyCaretState" in code
    assert "const [caretMode, setCaretMode] = useState(false);" in code
    assert "const submitFromReader = () => {" in code
    pre = _function_slice(code, "onMouseUp={onSelectText}", "{readerNodes}")
    for key in ('case "ArrowLeft"', 'case "ArrowRight"', 'case "ArrowUp"', 'case "ArrowDown"',
                'case "Home"', 'case "End"', 'case "PageUp"', 'case "PageDown"',
                'case "Escape"', 'case "Enter"'):
        assert key in pre, key
    assert "enterCaretMode();" in pre
    assert "submitFromReader();" in pre
    assert "e.nativeEvent.isComposing" in pre and "229" in pre
    assert "onBlur={() => {" in pre
    kbd_render = _function_slice(code, "function renderHighlighted(", "function errorText(")
    assert "kbd-selection" in kbd_render
    assert "kbd-caret" in kbd_render
    assert "const top = bar ? Math.ceil(bar.getBoundingClientRect().height + 12) : 44;" in code
    assert "caretEl.style.scrollMarginTop" in code
    assert 'ref={codeBarRef}' in code


def test_split_dialog_uses_preview_code_identity_after_rename():
    """Re-audit round 4 P1-11: header/confirmation follow server preview code identity."""
    split = _read(SRC / "SplitCodeDialog.tsx")
    assert "const previewCode = preview?.code || null;" in split
    assert "const displayName = previewCode?.name || (code.hierarchical_name || code.name);" in split
    assert "const displayPath = previewCode?.path || code.hierarchical_name || code.name;" in split
    assert "const displayRefCount = previewCode?.ref_counts?.own ?? code.reference_count;" in split
    notice = _function_slice(split, "const renameNotice = (res: SplitPreview): string | null => (", "const allowedParents =")
    assert "res.code.name !== code.name" in notice
    assert "renamed elsewhere" in notice
    assert "const notice = renameNotice(res);" in split
    assert "if (notice) setStaleNotice(notice);" in split
    assert "code_id: preview.code?.id || code.code_id," in split
    assert "aria-label={`Split code ${displayName}`}" in split
    assert "<h2>Split “{displayName}”</h2>" in split
    assert "Split “{displayName}” into {preview.new_codes.length} code(s) in {mode} mode." in split
    assert "`Split “${displayName}” into ${preview.new_codes.length} codes`" in split
    # No remaining stale prop-based confirmation labels.
    assert 'Split “{code.name}”' not in split
    assert "`Split “${code.name}”" not in split


def test_withdraw_always_sends_expected_source_ids_and_handles_409():
    """Round 5 P0-1: zero-link confirmation still pins the snapshot; 409 keeps dialog open."""
    p = _read(SRC / "PrivacyPanel.tsx")
    assert "ApiError" in p
    withdraw = _function_slice(p, "const withdrawConsent = () =>", "const toggleStatus = (consent: ConsentRow) =>")
    assert "expected_source_ids: [...withdrawTarget.source_ids]," in withdraw
    # Unconditional: the key is set before any length check.
    assert withdraw.find("expected_source_ids") < withdraw.find("withdrawTarget.source_ids.length > 0")
    assert "e instanceof ApiError && e.status === 409" in withdraw
    assert "await loadPrivacy();" in withdraw
    assert "setWithdrawError(" in withdraw
    assert "return;" in withdraw
    assert "setWithdrawTarget(null)" in withdraw
    # Error is rendered inside the dialog and cleared on open/close.
    dlg = _function_slice(p, "{withdrawTarget && (", "{settings === null")
    assert "withdrawError && (" in dlg
    assert 'role="alert"' in dlg
    assert "setWithdrawError(null);" in p


def test_logbook_first_withdrawal_timeline_and_propagation():
    """Round 5 P1-2/3/4: 0→1 clears edits; timeline drops rows; revision propagates to App."""
    lb = _read(SRC / "LogbookPanel.tsx")
    track = _function_slice(lb, "const prevPrivacyTrackRef = useRef<{", "const startEdit =")
    assert "prev.revision !== undefined && privacyRevision > prev.revision" in track
    assert "prev.known !== undefined && knownPrivacyRevision > prev.known" in track
    assert "prev.epoch !== undefined && prev.epoch !== privacyEpoch" in track
    assert "setEntries([]);" in track
    assert "void loadLogbook();" in track
    assert "setConfirmDialog(null);" in track
    assert "const entriesRef = useRef<LogbookEntryRow[]>([]);" in lb
    remove = _function_slice(lb, "const remove = (entry: LogbookEntryRow) => {", "const exportLog =")
    assert "entriesRef.current.some((row) => row.id === entry.id)" in remove
    assert "privacyTokenRef.current !== tokenAtOpen" in remove
    assert "onPrivacyAdopted?: (revision: number) => void;" in lb
    assert lb.count("onPrivacyAdoptedRef.current?.(generation)") >= 2
    app = _read(APP)
    j = app.find("<LogbookPanel")
    chunk = app[j: app.find("/>", j)]
    assert "onPrivacyAdopted={(rev) => {" in chunk
    assert "invalidatePrivacyRequests();" in chunk
    assert "void fetchProject();" in chunk


def test_reports_privacy_prop_changes_quarantine_clear_and_block_actions():
    """Round 5 P1-5: prop-change effect clears preview/draft/confirm; mutations blocked."""
    r = _read(SRC / "ReportsPanel.tsx")
    assert "if (knownPrivacyRevision > effectivePrivacyRef.current) {\n    effectivePrivacyRef.current" not in r
    load = _function_slice(r, "const loadLists = useCallback(", "useEffect(() => {\n    void loadLists();")
    assert "quarantineLocal();" in _function_slice(load, "if (rev > effectivePrivacyRef.current) {", "if (mountedRef.current && seq === listSeqRef.current && !state.rejected)")
    effect = _function_slice(r, "// Any project-level privacy change", "const loadDetail")
    assert "quarantineLocal();" in effect
    assert "void loadLists();" in effect
    assert "prevPrivacyPropsRef" in effect
    dl = _function_slice(r, "const downloadReport = (row: ReportRow) =>", "const summaryLines = useMemo")
    assert "if (localQuarantined) throw new Error" in dl
    delete_fn = _function_slice(r, "const deleteReport = (row: ReportRow) => {", "const downloadReport =")
    assert "localQuarantinedRef.current) return;" in delete_fn
    clear = _function_slice(r, "const clearSensitiveLocal = useCallback(() => {", "const quarantineLocal = useCallback(")
    for needle in ("setConfirmDialog(null);", "setDetail(null);", "setName(\"\");", "setSummary(null);"):
        assert needle in clear, needle


def test_prompt_chat_discards_superseded_save_and_prompt_loads():
    """Round 5 P1-6: delayed save/prompt list responses cannot restore redacted editors."""
    p = _read(SRC / "PromptChatPanel.tsx")
    load = _function_slice(p, "const loadPrompts = async (userId?: string): Promise<PromptRow[] | null> => {", "const loadSessions = async")
    assert "const token = privacyTokenRef.current;" in load
    assert "if (seq !== promptLoadSeqRef.current || token !== privacyTokenRef.current) {" in load
    assert "return null;" in load
    save = _function_slice(p, "const savePrompt = () => {", "const removePrompt = () => {")
    assert "const tokenAtStart = privacyTokenRef.current;" in save
    assert "const promptSeqAtStart = promptLoadSeqRef.current;" in save
    assert save.count("privacyTokenRef.current !== tokenAtStart") >= 3
    assert save.count("promptLoadSeqRef.current !== promptSeqAtStart") >= 2
    assert "if (!rows) return;" in save
    assert "selectPrompt(matched);" in save
    rem = _function_slice(p, "const removePrompt = () => {", "const openSession =")
    assert "if (!rows) return;" in rem
    assert "privacyTokenRef.current !== tokenAtOpen" in rem


def test_epoch_invalidation_clears_add_source_and_privacy_cache():
    """Round 5 P1-7: privacyEpoch bumps clear preserved drafts and consent details."""
    app = _read(APP)
    assert "}, [effectivePrivacyRevision, privacyEpoch, clearAnnouncements]);" in app
    eff = _function_slice(app, "setSplitCodeTarget(null);", "activeSource?.source.item_id")
    assert "setAddSourceOpen(false);" in eff
    assert "setSourceDraftStartedAt(null);" in eff
    app_chunk = app[app.find("<PrivacyPanel"):]
    app_chunk = app_chunk[: app_chunk.find("/>")]
    assert "privacyRevision={project?.privacy_revision ?? 0}" in app_chunk
    assert "knownPrivacyRevision={" in app_chunk
    assert "privacyEpoch={privacyEpoch}" in app_chunk

    p = _read(SRC / "PrivacyPanel.tsx")
    assert "privacyRevision?: number;" in p and "knownPrivacyRevision?: number;" in p
    assert "privacyEpoch?: number;" in p
    clear = _function_slice(p, "const clearLocalSensitive = useCallback(() => {", "const prevPrivacyRef")
    for needle in ("loadSeqRef.current += 1;", "setConsents([]);", "setStates([]);", "setTombstones([]);",
                   "setPseudonyms([]);", "setWithdrawTarget(null);", "setWithdrawError(null);",
                   "setLinkOpenId(null);", "setLinkSelection([]);", "setScan(null);"):
        assert needle in clear, needle
    eff = _function_slice(p, "const prevPrivacyRef = useRef", "const loadPrivacy = useCallback")
    assert "prev.rev !== undefined && prev.rev !== privacyRevision" in eff
    assert "prev.known !== undefined && prev.known !== knownPrivacyRevision" in eff
    assert "prev.epoch !== undefined && prev.epoch !== privacyEpoch" in eff
    assert "clearLocalSensitive();" in eff
    load = _function_slice(p, "const loadPrivacy = useCallback(async () => {", "useEffect(() => {\n    void loadPrivacy()")
    assert "if (seq !== loadSeqRef.current) return;" in load
    assert "if (seq === loadSeqRef.current) {" in load


def test_project_refresh_and_failed_detail_block_coding_and_whole_source():
    """Round 5 P1-8/9: refresh phase + failed detail block selection and whole-source coding."""
    app = _read(APP)
    assert "const projectRefreshRef = useRef(0);" in app
    assert "const [projectRefreshing, setProjectRefreshing] = useState(false);" in app
    assert "const detailStaleRef = useRef(false);" in app
    refresh = _function_slice(app, "const refresh = useCallback(async () => {", "useEffect(() => {\n    void refresh();")
    assert "projectRefreshRef.current += 1;" in refresh
    assert "setProjectRefreshing(true);" in refresh
    assert "if (activeSourceRef.current) detailStaleRef.current = true;" in refresh
    assert "setRefreshToken((v) => v + 1);" in refresh
    guard = _function_slice(app, "const requireFreshSelection = (): NonNullable<typeof selection> => {", "const codeSelection = () =>")
    assert "if (pendingDetailRef.current > 0 || projectRefreshRef.current > 0)" in guard
    assert "if (detailStaleRef.current)" in guard
    detail = _function_slice(app, "const loadSourceDetailInner = async (", "const loadSourceDetail = async (")
    assert "detailStaleRef.current = true;" in detail
    assert "detailStaleRef.current = false;" in detail
    j = app.find("<CodingPanel")
    chunk = app[j: app.find("/>", j)]
    assert "refreshing={projectRefreshing} refreshToken={refreshToken}" in chunk

    code = _read(SRC / "CodingPanel.tsx")
    assert "refreshing?: boolean;" in code and "refreshToken?: number;" in code
    assert "const detailStaleRef = useRef(false);" in code
    assert "}, [activeId, loadDetail, refreshKey, reloadTick, refreshToken]);" in code
    whole = _function_slice(code, "const codeWholeSource = () => {", "const createInVivo = () => {")
    assert "requireFreshDetail();" in whole
    assert "const total = Array.from(detail.source.plain_text || \"\").length;" in whole
    guard = _function_slice(code, "const requireFreshDetail = () => {", "const requireFreshSelection = () => {")
    assert "if (detailPendingRef.current > 0 || refreshing)" in guard
    assert "if (detailStaleRef.current)" in guard


def test_refresh_preserves_annotation_draft_on_identical_snapshot():
    """Round 5 P1-10: same-source identical refresh keeps annotation draft and selection."""
    app = _read(APP)
    detail = _function_slice(app, "const loadSourceDetailInner = async (", "const loadSourceDetail = async (")
    assert "const prevSource = activeSourceRef.current;" in detail
    assert "const sameSnapshot = Boolean(" in detail
    assert "prevSource.source.item_id === id" in detail
    assert '(prevSource.source.plain_text || "") === (detail.source.plain_text || "")' in detail
    assert "if (!sameSnapshot) {" in detail
    block = _function_slice(detail, "if (!sameSnapshot) {", "setSourceOrigin(")
    for needle in ("setSelection(null);", "setCaretMode(false);", 'setAnnotationText("");'):
        assert needle in block, needle


def test_codebook_hidden_dialog_does_not_capture_tab_or_escape():
    """Round 5 P1-11: hidden Codebook panel skips focus trap while inactive/hidden."""
    cb = _read(SRC / "CodebookPanel.tsx")
    assert 'import { isHiddenSubtree } from "./modalOpen";' in cb
    eff = _function_slice(cb, "const anyDialogOpen = Boolean(", "const draftKey = (id: string) =>")
    assert "if (!anyDialogOpen || !active) return;" in eff
    assert "isHiddenSubtree(el)" in eff
    assert "if (!active) return;" in eff
    assert "if (!top || isHiddenSubtree(top)) return;" in eff
    assert "}, [anyDialogOpen, active, confirm, createOpen, moveOpen, deleteOpen, mergeOpen," in eff


def test_coding_touch_replacements_sync_on_touchend_and_touchcancel():
    """Round 5 P1-12: touch selection replacement syncs like Sources."""
    code = _read(SRC / "CodingPanel.tsx")
    assert "const handler = (event: MouseEvent | TouchEvent) => {" in code
    assert 'document.addEventListener("touchend", handler);' in code
    assert 'document.addEventListener("touchcancel", handler);' in code
    assert 'document.removeEventListener("touchend", handler);' in code
    assert 'document.removeEventListener("touchcancel", handler);' in code
    app = _read(APP)
    assert 'document.addEventListener("touchend", handler);' in app
    assert 'document.addEventListener("touchcancel", handler);' in app


def test_refresh_pending_blocks_coding_and_resize_draft_tracks_fresh_ref():
    """Rereview5: project refresh state reaches shortcut handlers; open resize
    drafts adopt authoritative offsets after a detail refresh."""
    app = _read(APP)
    fetch = _function_slice(app, "const fetchProject = useCallback(async () => {", "const refresh = useCallback(")
    assert "projectRefreshRef.current += 1;" in fetch
    assert "setProjectRefreshing(true);" in fetch
    assert "} finally {" in fetch
    assert "setProjectRefreshing(projectRefreshRef.current > 0);" in fetch
    coding = _read(SRC / "CodingPanel.tsx")
    assert "refreshing]);" in coding
    detail = _function_slice(coding, "const loadDetail = useCallback(async (", "useEffect(() => {")
    assert "const fresh = (res.references || []).find((ref) => ref.id === cur);" in detail
    assert "setEditStart(String(fresh.start_x));" in detail
    assert "setEditLength(String(fresh.length_x));" in detail
