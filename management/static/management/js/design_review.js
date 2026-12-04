/* Presentation only: existing Django forms own authorization and review decisions. */
window.fabroInitDesignReview = function (root, scope, voice) {
    'use strict';
    voice = voice || window.fabroReviewVoice;
    const tabs = Array.from(root.querySelectorAll('[data-review-stage]')).filter(tab => !tab.disabled);
    const panels = Array.from(root.querySelectorAll('[data-review-panel]'));
    scope.listen(document, 'fabro:access-changed', async event => {
        const host = root.querySelector('[data-access-history]');
        if (!host || root.getRootNode() !== document) return;
        const keys = ['design.history', 'design_approval.history'];
        if (!keys.some(key => event.detail.permissions[key] !== event.detail.previous[key])) return;
        voice?.stopPlaybackWithin(host);
        if (!keys.every(key => event.detail.permissions[key])) { host.replaceChildren(); return; }
        try {
            const response = await scope.fetch(location.pathname, { cache: 'no-store', credentials: 'same-origin' });
            if (!response.ok || response.redirected) return;
            const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
            if (!keys.every(key => window.fabroActivityAllowed(key)) || event.detail.version !== window.fabroActivityAccess?.version) return;
            const next = fresh.querySelector('[data-access-history]');
            if (!next) return;
            host.replaceChildren(...Array.from(next.childNodes));
            const notes = JSON.parse(fresh.querySelector('#design-review-voice-notes')?.textContent || '[]');
            if (voice?.populateHistory) voice.populateHistory(host, notes);
            root.querySelectorAll('[data-recorded-review]').forEach(record => {
                const source = fresh.querySelector(`[data-recorded-review="${record.dataset.recordedReview}"]`);
                if (!source) return;
                voice?.stopPlaybackWithin(record); record.replaceChildren(...Array.from(source.childNodes));
                if (voice?.populateHistory) voice.populateHistory(record, notes);
            });
        } catch (_) { /* Reconnection revalidation remains available. */ }
    });
    function selectStage(role, focus = false) {
        tabs.forEach(tab => {
            const selected = tab.dataset.reviewStage === role;
            tab.setAttribute('aria-selected', String(selected));
            tab.tabIndex = selected || (!role && tab === tabs[0]) ? 0 : -1;
            if (selected && focus) tab.focus();
        });
        panels.forEach(panel => {
            const hidden = panel.dataset.reviewPanel !== role;
            if (hidden && !panel.hidden) voice?.suspendWithin(panel);
            panel.hidden = hidden;
        });
        const prompt = root.querySelector('[data-review-select-prompt]');
        if (prompt) prompt.hidden = Boolean(role);
    }
    selectStage(root.dataset.initialStage);
    tabs.forEach(tab => {
        scope.listen(tab, 'click', () => { if (!tab.disabled) selectStage(tab.dataset.reviewStage); });
        scope.listen(tab, 'keydown', event => {
            if (event.altKey || event.ctrlKey || event.metaKey) return;
            const enabled = tabs.filter(item => !item.disabled), current = enabled.indexOf(tab);
            const target = event.key === 'Home' ? 0 : event.key === 'End' ? enabled.length - 1
                : event.key === 'ArrowRight' ? (current + 1) % enabled.length
                    : event.key === 'ArrowLeft' ? (current + enabled.length - 1) % enabled.length : -1;
            if (target < 0) return;
            event.preventDefault(); if (enabled[target]) selectStage(enabled[target].dataset.reviewStage, true);
        });
    });
    scope.listen(root, 'click', event => {
        if (event.target.closest('[data-confirm-decline]') && !window.confirm('Are you sure you want to decline this design and request changes?')) event.preventDefault();
        if (root.classList.contains('comparison-approval-document')) return;
        const resetBtn = event.target.closest('[data-reset-stage-btn]');
        if (resetBtn) {
            const dialog = root.querySelector('[data-reset-confirm-dialog]');
            const form = dialog?.querySelector('[data-reset-confirm-form]');
            if (!dialog || !form) return;
            const stage = resetBtn.dataset.resetStageBtn || '';
            const stageLabel = resetBtn.dataset.resetStageLabel || stage.toUpperCase();
            form.querySelector('[data-reset-input-stage]').value = stage;
            form.querySelector('[data-reset-input-cycle]').value = resetBtn.dataset.resetCycle || '';
            form.querySelector('[data-reset-input-status]').value = resetBtn.dataset.resetCurrentStatus || '';
            form.querySelector('[data-reset-input-decided-at]').value = resetBtn.dataset.resetDecidedAt || '';
            const reasonEl = form.querySelector('[name="reason"]');
            if (reasonEl) reasonEl.value = '';
            const titleEl = dialog.querySelector('[data-reset-dialog-title]');
            const bodyEl = dialog.querySelector('[data-reset-dialog-body]');
            if (titleEl) titleEl.textContent = `Reset ${stageLabel} decision?`;
            if (bodyEl) bodyEl.textContent = `${stageLabel} will return to Pending for a fresh decision. Other stage decisions and revision history remain unchanged.`;
            const submitBtn = form.querySelector('[data-reset-submit]');
            if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = 'Reset to Pending'; }
            if (typeof dialog.showModal === 'function' && !dialog.open) dialog.showModal();
            else dialog.setAttribute('open', '');
            reasonEl?.focus();
            return;
        }
        if (event.target.closest('[data-reset-cancel]')) {
            const dialog = root.querySelector('[data-reset-confirm-dialog]');
            if (dialog?.open && typeof dialog.close === 'function') dialog.close();
            else dialog?.removeAttribute('open');
        }
    });
    const resetDialog = !root.classList.contains('comparison-approval-document') ? root.querySelector('[data-reset-confirm-dialog]') : null;
    if (resetDialog) {
        scope.listen(resetDialog, 'click', event => {
            if (event.target === resetDialog) {
                if (typeof resetDialog.close === 'function') resetDialog.close();
                else resetDialog.removeAttribute('open');
            }
        });
        const resetForm = resetDialog.querySelector('[data-reset-confirm-form]');
        if (resetForm) {
            scope.listen(resetForm, 'submit', event => {
                const submitBtn = resetForm.querySelector('[data-reset-submit]');
                if (submitBtn?.disabled) { event.preventDefault(); return; }
                if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = 'Resetting…'; }
            });
        }
    }

    const media = root.querySelector('[data-review-media]');
    if (!media) return;
    const imageItems = JSON.parse(document.getElementById('design-preview-images')?.textContent || '[]');
    if (imageItems.length < 2) document.querySelectorAll('#designImageViewer [data-viewer-action="previous"], #designImageViewer [data-viewer-action="next"]').forEach(button => { button.hidden = true; });
    const image = media.querySelector('[data-review-image]');
    const loading = media.querySelector('[data-review-loading]');
    const error = media.querySelector('[data-review-error]');
    function imageState() {
        loading.hidden = image.complete;
        error.hidden = !image.complete || Boolean(image.naturalWidth);
        image.hidden = image.complete && !image.naturalWidth;
        image.closest('button').hidden = image.hidden;
    }
    if (image) {
        scope.listen(image, 'load', imageState); scope.listen(image, 'error', imageState); imageState();
    }
    const canvas = media.querySelector('[data-review-pdf-canvas]');
    let task = null, pdf = null, rendering = null, generation = 0, renderNumber = 0, resizeFrame = null;
    async function renderPdf() {
        if (!pdf || scope.signal.aborted) return;
        const token = ++renderNumber;
        rendering?.cancel();
        const page = await pdf.getPage(1);
        if (token !== renderNumber || scope.signal.aborted) return;
        const base = page.getViewport({ scale: 1 });
        const width = Math.max(100, media.clientWidth - 32);
        const viewport = page.getViewport({ scale: Math.min(width / base.width, 510 / base.height) });
        const ratio = Math.min(devicePixelRatio || 1, 2);
        canvas.width = Math.ceil(viewport.width * ratio); canvas.height = Math.ceil(viewport.height * ratio);
        rendering = page.render({ canvasContext: canvas.getContext('2d'), viewport, transform: ratio === 1 ? null : [ratio, 0, 0, ratio, 0, 0] });
        try { await rendering.promise; }
        catch (failure) { if (failure.name !== 'RenderingCancelledException') throw failure; }
        if (token === renderNumber && !scope.signal.aborted) { canvas.hidden = false; loading.hidden = true; error.hidden = true; }
    }
    async function loadPdf() {
        const token = ++generation;
        renderNumber++; rendering?.cancel();
        const previous = task; task = pdf = null;
        previous?.destroy().catch(() => { });
        loading.hidden = false; error.hidden = true; canvas.hidden = true;
        try {
            const next = await window.fabroCreateDesignPdfTask({ id: JSON.parse(document.getElementById('review-design-id').textContent) });
            if (token !== generation || scope.signal.aborted) { next.destroy().catch(() => { }); return; }
            task = next;
            const documentPdf = await next.promise;
            if (token !== generation || scope.signal.aborted) return;
            pdf = documentPdf;
            await renderPdf();
        } catch (_failure) {
            if (token === generation && !scope.signal.aborted) { loading.hidden = true; error.hidden = false; canvas.hidden = true; }
        }
    }
    if (canvas) {
        loadPdf();
        let width = media.clientWidth;
        const observer = new ResizeObserver(() => {
            if (Math.abs(width - media.clientWidth) < 1) return;
            width = media.clientWidth;
            cancelAnimationFrame(resizeFrame);
            resizeFrame = requestAnimationFrame(() => renderPdf().catch(() => { loading.hidden = true; error.hidden = false; }));
        });
        observer.observe(media); scope.onCleanup(() => observer.disconnect());
        root.querySelectorAll('[data-review-pdf]').forEach(button => scope.listen(button, 'click', () => {
            window.openDesignPdfViewer({ id: JSON.parse(document.getElementById('review-design-id').textContent), title: root.querySelector('.review-file-metadata h2').textContent }, button);
        }));
    }
    const retry = root.querySelector('[data-review-retry]');
    if (retry) scope.listen(retry, 'click', () => {
        if (canvas) loadPdf();
        else { loading.hidden = false; error.hidden = true; image.hidden = false; image.src = image.src; }
    });
    scope.onCleanup(() => { generation++; renderNumber++; rendering?.cancel(); task?.destroy().catch(() => { }); cancelAnimationFrame(resizeFrame); });
};
window.fabroOnPageLoad(() => {
    const root = document.querySelector('.design-review-page');
    if (root) window.fabroInitDesignReview(root, window.fabroCreatePageScope());
});
