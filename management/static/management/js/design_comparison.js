/* Independent view state; no approval mutations. Exported for terminal unit tests. */
(function () {
    'use strict';
    class ComparisonPanelState {
        constructor(files = []) { this.files = files; this.index = -1; this.page = 1; this.fit(); }
        current() { return this.files[this.index] || null; }
        select(index) {
            this.index = this.files.length ? (index % this.files.length + this.files.length) % this.files.length : -1;
            this.page = 1; this.fit(); return this.current();
        }
        move(delta) { return this.select(this.index + delta); }
        changePage(delta, count) { this.page = Math.max(1, Math.min(count, this.page + delta)); return this.page; }
        fit() { this.scale = 1; this.x = this.y = 0; }
        zoom(factor, pdf = false) { this.scale = Math.max(pdf ? 0.25 : 1, Math.min(pdf ? 4 : 8, this.scale * factor)); }
    }
    function clampPan(value, content, container) { const bound = Math.max(0, (content - container) / 2); return Math.max(-bound, Math.min(bound, value)); }
    function comparisonSelection(data, id) {
        if (!Array.isArray(data.references) || !Array.isArray(data.uploads)) throw new Error('Invalid comparison');
        const reference = data.references.findIndex(file => file.id === Number(id));
        const anchor = data.uploads.findIndex(file => file.id === Number(id));
        const upload = data.uploads.findIndex(file => file.id === data.latest_upload_id);
        if (reference < 0 && anchor < 0 || data.uploads.length && upload < 0) throw new Error('Invalid comparison');
        // The server resolves the latest timestamp/PK; array order has no authority.
        return { reference: reference < 0 ? 0 : reference, upload,
            side: reference < 0 ? 'upload' : 'reference' };
    }
    if (typeof module !== 'undefined' && module.exports) module.exports = { ComparisonPanelState, clampPan, comparisonSelection };
    if (typeof window === 'undefined') return;
    window.fabroOnPageLoad(() => {
        const dialog = document.getElementById('designComparisonViewer');
        if (!dialog || dialog.dataset.initialized) return;
        dialog.dataset.initialized = 'true';
        const scope = window.fabroCreatePageScope();
        const home = document.createComment('comparison-viewer-home'); dialog.before(home);
        const notice = dialog.querySelector('[data-comparison-notice]');
        const information = dialog.querySelector('[data-comparison-information]');
        const reviewHost = dialog.querySelector('[data-comparison-approval-files]');
        const approvalPanel = dialog.querySelector('[data-comparison-approval]');
        const chatHost = dialog.querySelector('[data-comparison-pattern-chat]');
        const approvalEntries = new Map();
        const EXPECTED_CHAT_CONTRACT = 'bug015-voice-preview-v2';
        let currentApproval = null;
        let sharedChat = null, sharedChatScope = null, sharedChatPatternId = null, sharedChatRoot = null;
        let sharedChatMountPromise = null;
        let chatRecoveryPromise = null;
        let manifest = null, request = null, openToken = 0, restore = null, opener = null, activeSide = 'upload';
        let manifestRequest = 0, selectionRevision = 0, manifestReadAt=0, pendingUpload=null;
        const sync = window.fabroCreateGallerySync({root:dialog, signal:scope.signal,
            canCheck:()=>dialog.open && !!manifest && !currentApproval?.submitting,
            check:signal=>Date.now()-manifestReadAt<1000 ? true : refreshManifest({signal})});
        scope.listen(document, 'fabro:design-data-refreshed', event => {
            if(dialog.open && manifest?.vehicle_id===Number(event.detail.vehicleId))refreshManifest().catch(()=>{});
        });
        scope.listen(document, 'fabro:designer-uploaded', event => {
            if (!dialog.open) return;
            if (!manifest) { pendingUpload={...event.detail}; return; }
            if (!uploadInContext(event.detail,manifest)) return;
            refreshManifest({uploadedId:Number(event.detail.imageId)}).catch(()=>{});
        });
        function uploadInContext(detail,data) {
            return data.vehicle_id ? Number(detail.vehicleId)===data.vehicle_id : data.folder_id && Number(detail.folderId)===data.folder_id;
        }
        scope.listen(document, 'fabro:access-changed', async event => {
            if (!dialog.open || !manifest) return;
            manifestRequest++;
            const token = openToken, id = manifest.selected_id;
            try {
                const response = await fetch(`/api/design-images/${id}/comparison/`, {credentials: 'same-origin', cache: 'no-store', signal: scope.signal});
                if (token !== openToken || !dialog.open || event.detail.version !== window.fabroActivityAccess?.version) return;
                if (!response.ok || response.redirected) {
                    for (const p of Object.values(panels)) { clearPanel(p); p.model = new ComparisonPanelState(); carousel(p); }
                    for (const entry of approvalEntries.values()) entry.host.hidden = true;
                    notice.textContent = 'Comparison access changed. Select an authorized file to continue.'; notice.hidden = false; return;
                }
                const fresh = await response.json();
                if (token !== openToken || !dialog.open || event.detail.version !== window.fabroActivityAccess?.version) return;
                manifest = fresh;
                for (const [side, files] of [['reference', fresh.references], ['upload', fresh.uploads]]) {
                    const p = panels[side], selected = p.model.current()?.id;
                    p.model.files = files; p.model.index = files.findIndex(file => file.id === selected);
                    if (p.model.index < 0) { p.model.select(side==='upload' ? files.findIndex(file=>file.id===fresh.latest_upload_id) : 0); loadPanel(p); }
                    carousel(p); updateControls(p);
                }
                // Unsaved text and voice drafts remain mounted. Declarative gates
                // revoke their actions; clean forms can be safely reauthorized.
                for (const [key, entry] of approvalEntries) {
                    if (!dirty(entry) && !entry.submitting) { entry.scope.dispose(); entry.host.remove(); approvalEntries.delete(key); }
                    else if (['design.history', 'design_approval.history'].some(name => event.detail.permissions[name] !== event.detail.previous[name])) {
                        // Reauthorize recorded content without replacing draft forms.
                        const historyResponse = await fetch(entry.url, {credentials: 'same-origin', cache: 'no-store', signal: entry.scope.signal});
                        if (!historyResponse.ok || historyResponse.redirected || token !== openToken) continue;
                        const source = new DOMParser().parseFromString(await historyResponse.text(), 'text/html');
                        if (event.detail.version !== window.fabroActivityAccess?.version) continue;
                        const history = source.querySelector('.workspace-history'), old = entry.root.querySelector('.workspace-history');
                        if (old) entry.voice?.stopPlaybackWithin(old);
                        if (history) { if (old) old.replaceWith(history); else entry.root.querySelector('.comparison-approval-document').append(history); populateVoice(entry, history, source); }
                        else old?.remove();
                        entry.root.querySelectorAll('[data-recorded-review]').forEach(record => {
                            const next = source.querySelector(`[data-recorded-review="${record.dataset.recordedReview}"]`);
                            if (!next) return;
                            entry.voice?.stopPlaybackWithin(record); record.replaceChildren(...Array.from(next.childNodes)); populateVoice(entry, record, source);
                        });
                    }
                }
                if (sharedChat) {
                    sharedChat.updateAccess?.();
                    if (window.fabroActivityAllowed && !window.fabroActivityAllowed('design.chat_view')) {
                        if (chatHost) chatHost.hidden = true;
                    } else if (chatHost) {
                        chatHost.hidden = false;
                    }
                }
                if (sharedChatRoot && window.fabroActivityAccess?.apply) {
                    window.fabroActivityAccess.apply(sharedChatRoot);
                }
                await updateApproval(); metadata(); window.fabroActivityAccess?.apply();
            } catch (_) { /* Offline: retain drafts; every eventual POST is authorized. */ }
        });
        function node(tag, className, text) { const el = document.createElement(tag); if (className) el.className = className; if (text !== undefined) el.textContent = text; return el; }
        function privateUrl(file, key = 'url') {
            const url = new URL(file[key], location.origin);
            if (url.origin !== location.origin || url.pathname !== `/design-images/${file.id}/comparison-file/`) throw new Error('Invalid file destination');
            return url.href;
        }
        function size(value) { return value ? value >= 1048576 ? `${(value / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(value / 1024))} KB` : ''; }
        const panels = Object.fromEntries(['reference', 'upload'].map(side => {
            const root = dialog.querySelector(`[data-comparison-panel="${side}"]`);
            const carousel = dialog.querySelector(`[data-comparison-carousel="${side}"]`);
            return [side, { side, root, carousel, model: new ComparisonPanelState(), stage: root.querySelector('[data-panel-stage]'), image: root.querySelector('[data-panel-image]'), canvas: root.querySelector('[data-panel-canvas]'), message: root.querySelector('[data-panel-message]'), fallback: root.querySelector('[data-panel-fallback]'), pointers: new Map(), task: null, pdf: null, renderTask: null, token: 0, renderToken: 0, frame: null }];
        }));
        function active(side) {
            activeSide = side;
            for (const p of Object.values(panels)) p.root.dataset.active = String(p.side === side);
            const file = panels[side].model.current(), link = dialog.querySelector('[data-comparison-download]');
            link.hidden = !file?.download; if (file?.download) link.href = privateUrl(file, 'download'); else link.removeAttribute('href');
        }
        function updateControls(p) {
            const file = p.model.current(), pdf = file?.type === 'pdf';
            p.root.querySelector('[data-panel-counter]').textContent = `${file ? p.model.index + 1 : 0} / ${p.model.files.length}`;
            p.root.querySelector('[data-panel-zoom]').textContent = `${Math.round(p.model.scale * 100)}%`;
            const media = file && ['pdf', 'image'].includes(file.type);
            for (const action of ['in', 'out', 'fit']) p.root.querySelector(`[data-panel-action="${action}"]`).disabled = !media;
            for (const action of ['previous', 'next']) p.root.querySelector(`[data-panel-action="${action}"]`).disabled = p.model.files.length < 2;
            for (const button of p.carousel.querySelectorAll('[data-carousel-step]')) button.disabled = p.model.files.length < 2;
            p.root.querySelector('[data-pdf-controls]').hidden = !pdf;
            p.root.querySelector('[data-pdf-counter]').textContent = `${p.pdf ? p.model.page : 0} / ${p.pdf?.numPages || 0}`;
            p.root.querySelector('[data-panel-action="pdf-previous"]').disabled = !p.pdf || p.model.page <= 1;
            p.root.querySelector('[data-panel-action="pdf-next"]').disabled = !p.pdf || p.model.page >= p.pdf.numPages;
            p.carousel.querySelectorAll('[data-file-index]').forEach(button => button.setAttribute('aria-pressed', String(Number(button.dataset.fileIndex) === p.model.index)));
        }
        function clearPanel(p) {
            p.token++; p.renderToken++;
            for (const id of p.pointers.keys()) if (p.stage.hasPointerCapture(id)) p.stage.releasePointerCapture(id);
            p.pointers.clear(); p.gesture = null;
            p.renderTask?.cancel(); p.renderTask = null;
            const task = p.task; p.task = p.pdf = null;
            task?.destroy().catch(() => {});
            cancelAnimationFrame(p.frame);
            p.image.onload = p.image.onerror = null; p.image.removeAttribute('src'); p.image.style.transform = ''; p.image.hidden = true;
            p.canvas.width = p.canvas.height = 0; p.canvas.style.width = p.canvas.style.height = ''; p.canvas.hidden = true;
            p.stage.scrollTop = p.stage.scrollLeft = 0;
            p.fallback.hidden = true; p.message.hidden = true;
            p.root.querySelector('[data-panel-action="retry"]').hidden = true;
        }
        function fail(p) {
            p.image.hidden = p.canvas.hidden = true;
            p.message.textContent = 'File unavailable. Check your access or try again.'; p.message.hidden = false;
            p.root.querySelector('[data-panel-action="retry"]').hidden = false;
        }
        function paintImage(p) {
            if (!p.image.naturalWidth || p.image.hidden || !p.stage.getClientRects().length) return;
            const fit = Math.min(p.stage.clientWidth / p.image.naturalWidth, p.stage.clientHeight / p.image.naturalHeight);
            p.model.x = clampPan(p.model.x, p.image.naturalWidth * fit * p.model.scale, p.stage.clientWidth);
            p.model.y = clampPan(p.model.y, p.image.naturalHeight * fit * p.model.scale, p.stage.clientHeight);
            p.image.style.transform = `translate3d(${p.model.x}px, ${p.model.y}px, 0) scale(${p.model.scale})`;
        }
        async function renderPdf(p) {
            if (!p.pdf || !dialog.open || !p.stage.getClientRects().length) return;
            const token = ++p.renderToken, documentPdf = p.pdf;
            p.renderTask?.cancel();
            try {
                const page = await documentPdf.getPage(p.model.page);
                if (token !== p.renderToken || documentPdf !== p.pdf || !dialog.open) return;
                const original = page.getViewport({ scale: 1 });
                const fit = Math.max(100, p.stage.clientWidth - 24) / original.width;
                const viewport = page.getViewport({ scale: fit * p.model.scale });
                const ratio = Math.min(devicePixelRatio || 1, 2, Math.sqrt(16000000 / (viewport.width * viewport.height)));
                p.canvas.width = Math.ceil(viewport.width * ratio); p.canvas.height = Math.ceil(viewport.height * ratio);
                p.canvas.style.width = `${viewport.width}px`; p.canvas.style.height = `${viewport.height}px`;
                const render = page.render({ canvasContext: p.canvas.getContext('2d'), viewport, transform: [ratio, 0, 0, ratio, 0, 0] });
                p.renderTask = render; await render.promise;
                if (token !== p.renderToken || !dialog.open) return;
                p.canvas.hidden = false; p.message.hidden = true; updateControls(p);
            } catch (failure) {
                if (token === p.renderToken && dialog.open && failure.name !== 'RenderingCancelledException') fail(p);
            }
        }
        async function loadPanel(p) {
            clearPanel(p);
            const file = p.model.current(), token = p.token;
            if(p.side==='upload')updateStamp();
            p.root.querySelector('[data-panel-title]').textContent = p.side === 'upload' ? `Designer Upload${file?.cycle ? ' · Rev ' + file.cycle : ''}` : file?.type === 'pdf' ? 'Reference PDF' : file?.type === 'image' ? 'Reference Image' : 'Reference Viewer';
            p.root.querySelector('[data-panel-file]').textContent = file?.title || '';
            p.stage.dataset.type = file?.type || 'empty';
            updateControls(p);
            if (!file) { p.message.textContent = p.side === 'reference' ? 'No authorized reference files in this context.' : 'No designer uploads available'; p.message.hidden = false; return; }
            try {
                if (file.type === 'image') {
                    p.message.textContent = 'Loading image…'; p.message.hidden = false;
                    p.image.alt = file.title;
                    p.image.onload = () => { if (token === p.token && dialog.open) { p.message.hidden = true; p.image.hidden = false; paintImage(p); } };
                    p.image.onerror = () => { if (token === p.token && dialog.open) fail(p); };
                    p.image.src = privateUrl(file);
                } else if (file.type === 'pdf') {
                    p.message.textContent = 'Loading PDF…'; p.message.hidden = false;
                    const task = await window.fabroCreateDesignPdfTask({ original_url: privateUrl(file) });
                    if (token !== p.token || !dialog.open) { task.destroy().catch(() => {}); return; }
                    p.task = task; const pdf = await task.promise;
                    if (token !== p.token || !dialog.open) return;
                    p.pdf = pdf; await renderPdf(p);
                } else {
                    p.fallback.querySelector('[data-fallback-title]').textContent = file.title;
                    p.fallback.querySelector('[data-fallback-meta]').textContent = [file.extension, size(file.size), 'Preview is not available for this format.'].filter(Boolean).join(' · ');
                    const download = p.fallback.querySelector('[data-fallback-download]'); download.hidden = !file.download; if (file.download) download.href = privateUrl(file, 'download'); p.fallback.hidden = false;
                }
            } catch (_failure) { if (token === p.token && dialog.open) fail(p); }
        }
        function metadata() {
            if (!manifest) return;
            dialog.querySelector('[data-comparison-identity]').textContent = manifest.identity || '';
            updateStamp();
            const reference = panels.reference.model.current(), upload = panels.upload.model.current();
            information.replaceChildren();
            const fields = [['Vehicle', manifest.vehicle || 'Unassigned'], ['Pattern', manifest.pattern], ['Revision', upload?.cycle],
                ['Reference set', manifest.references.length], ['Designer uploads', manifest.uploads.length],
                ['Reference', reference?.title], ['Reference size', size(reference?.size)], ['Designer file', upload?.title],
                ['File size', size(upload?.size)], ['Uploader', upload?.uploader], ['Uploaded', upload?.date]];
            for (const [label, value] of fields) if (value !== undefined && value !== null && value !== '') {
                const field = node('span', '', label + ': '); field.append(node('strong', '', String(value))); information.append(field);
            }
        }
        function updateStamp() {
            const file = panels.upload.model.current(), stamp = dialog.querySelector('[data-comparison-stamp]');
            const final = ['approved','rejected'].includes(file?.approval_status) ? file.approval_status : '';
            stamp.hidden = !final; stamp.dataset.outcome = final;
            stamp.textContent = final.toUpperCase();
            stamp.setAttribute('aria-label',final ? `Final outcome for ${file.title}: ${final}` : 'Pending review');
        }
        function signature(file) { return JSON.stringify([file?.cycle,file?.approval_status,file?.history]); }
        async function refreshManifest({uploadedId=null, signal=scope.signal}={}) {
            if (!manifest || !dialog.open) return;
            const token = openToken, sequence = ++manifestRequest, revision = selectionRevision, accessVersion=window.fabroActivityAccess?.version;
            const response = await fetch(`/api/design-images/${manifest.selected_id}/comparison/`, {credentials:'same-origin',cache:'no-store',signal});
            if (token !== openToken || sequence !== manifestRequest || !dialog.open || accessVersion!==window.fabroActivityAccess?.version) return;
            if (!response.ok || response.redirected) {
                for (const p of Object.values(panels)) { clearPanel(p); p.model = new ComparisonPanelState(); carousel(p); loadPanel(p); }
                for (const entry of approvalEntries.values()) entry.host.hidden=true;
                manifest=null; updateStamp(); dialog.querySelector('[data-comparison-identity]').textContent='';
                information.replaceChildren(); notice.textContent='Comparison access changed. Select an authorized file to continue.'; notice.hidden=false; return;
            }
            const fresh = await response.json();
            if (token !== openToken || sequence !== manifestRequest || !dialog.open || accessVersion!==window.fabroActivityAccess?.version) return;
            comparisonSelection(fresh,fresh.selected_id);
            manifest=fresh;
            manifestReadAt=Date.now();
            for (const [side,files] of [['reference',fresh.references],['upload',fresh.uploads]]) {
                const p=panels[side], oldId=p.model.current()?.id;
                const focused=p.carousel.contains(document.activeElement);
                let id=oldId;
                if (side==='upload' && uploadedId && revision===selectionRevision && files.some(file=>file.id===uploadedId)) id=fresh.latest_upload_id;
                p.model.files=files;
                const index=files.findIndex(file=>file.id===id);
                if (index<0 || id!==oldId) {
                    const fallback=side==='upload' ? files.findIndex(file=>file.id===fresh.latest_upload_id) : 0;
                    p.model.select(index<0 ? fallback : index); loadPanel(p);
                } else {
                    p.model.index=index;
                    p.root.querySelector('[data-panel-file]').textContent=p.model.current()?.title || '';
                    if(side==='upload')p.root.querySelector('[data-panel-title]').textContent=`Designer Upload${p.model.current()?.cycle ? ' · Rev '+p.model.current().cycle : ''}`;
                }
                carousel(p); updateControls(p);
                if (focused) p.carousel.querySelector(`[data-file-index="${p.model.index}"]`)?.focus({preventScroll:true});
            }
            for (const [id,entry] of approvalEntries) {
                const file=fresh.uploads.find(file=>file.id===id);
                if (!dirty(entry) && !entry.submitting && entry.signature!==signature(file)) {
                    entry.scope.dispose(); entry.host.remove(); approvalEntries.delete(id);
                    if(currentApproval===entry)currentApproval=null;
                }
            }
            metadata(); updateApproval(); active(activeSide);
        }
        function workspaceScope() {
            const controller = new AbortController(), cleanups = [];
            return { signal: controller.signal,
                listen(target, type, callback, options = {}) { target.addEventListener(type, callback, {...options, signal: controller.signal}); },
                onCleanup(callback) { cleanups.push(callback); },
                dispose() { controller.abort(); cleanups.splice(0).forEach(callback => callback()); },
            };
        }
        function workspaceUrl(file) {
            const url = new URL(file.workspace_url, location.origin);
            if (url.origin !== location.origin || url.pathname !== `/design-approvals/${file.id}/` || url.search !== '?workspace=comparison') throw new Error('Invalid approval destination');
            return url.href;
        }
        function dirty(entry) {
            return entry?.root && (entry.voice?.hasDraft(entry.root) || Array.from(entry.root.querySelectorAll('.review-decision-form')).some(form =>
                form.querySelector('textarea')?.value || form.querySelector('[name="change_type"]')?.value === 'major'));
        }
        function feedback(entry, message, kind = 'error') {
            const host = entry.root.querySelector('[data-workspace-feedback]');
            host.replaceChildren(node('p', `workspace-feedback ${kind}`, message));
        }
        function destroySharedChat() {
            sharedChatMountPromise = null;
            if (sharedChat) {
                try { sharedChat.destroy?.(); } catch (_) {}
                sharedChat = null;
            }
            if (sharedChatScope) {
                try { sharedChatScope.dispose(); } catch (_) {}
                sharedChatScope = null;
            }
            sharedChatPatternId = null;
            if (sharedChatRoot) {
                sharedChatRoot.replaceChildren();
            }
            if (chatHost) {
                chatHost.hidden = true;
            }
            if (approvalPanel) {
                approvalPanel.dataset.hasChat = 'false';
            }
        }
        function safeAssetUrl(rawUrl, fallbackPath) {
            try {
                const parsed = new URL(rawUrl || fallbackPath, location.origin);
                if (parsed.origin === location.origin && parsed.pathname.startsWith('/static/')) {
                    return parsed.href;
                }
            } catch (_) {}
            return new URL(fallbackPath, location.origin).href;
        }
        function isCompatibleChatInit(expectedContract) {
            return Boolean(
                window.fabroInitPatternChat
                && window.fabroInitPatternChat.CONTRACT_VERSION === expectedContract
            );
        }
        function ensureCompatibleChatController(docRoot, expectedContract) {
            if (isCompatibleChatInit(expectedContract)) return Promise.resolve(true);
            if (chatRecoveryPromise) return chatRecoveryPromise;
            const scriptUrl = safeAssetUrl(docRoot?.dataset.patternChatJs, '/static/management/js/pattern_chat.js?v=20261201-bug015a');
            function loadScript(src) {
                return new Promise(resolve => {
                    const script = document.createElement('script');
                    script.src = src;
                    script.async = false;
                    script.dataset.fabroRecoveryAsset = expectedContract;
                    const finish = () => resolve(isCompatibleChatInit(expectedContract));
                    script.addEventListener('load', finish, { once: true });
                    script.addEventListener('error', () => resolve(false), { once: true });
                    document.head.append(script);
                });
            }
            chatRecoveryPromise = loadScript(scriptUrl)
                .then(ok => {
                    if (ok || scriptUrl.includes('_fabro_recover=')) return ok;
                    const sep = scriptUrl.includes('?') ? '&' : '?';
                    return loadScript(`${scriptUrl}${sep}_fabro_recover=${Date.now()}`);
                })
                .finally(() => {
                    chatRecoveryPromise = null;
                });
            return chatRecoveryPromise;
        }
        function renderChatCompatibilityNotice(message) {
            if (!sharedChatRoot) return;
            const existing = sharedChatRoot.querySelector('[data-chat-compat-notice]');
            if (existing) { existing.textContent = message; return; }
            const box = node('div', 'chat-readonly-notice', message);
            box.dataset.chatCompatNotice = 'true';
            box.setAttribute('role', 'status');
            box.style.margin = '10px';
            const bottom = sharedChatRoot.querySelector('#patternChatBottomRegion');
            if (bottom) bottom.replaceChildren(box);
            else sharedChatRoot.append(box);
        }
        function waitForShadowStylesheets(links, signal) {
            const list = Array.from(links || []).filter(link => link && link.rel === 'stylesheet');
            if (!list.length) return Promise.resolve();
            return Promise.all(list.map(link => new Promise(resolve => {
                if (signal?.aborted || link.sheet) { resolve(); return; }
                let settled = false;
                const done = () => {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer);
                    link.removeEventListener('load', done);
                    link.removeEventListener('error', done);
                    signal?.removeEventListener('abort', done);
                    resolve();
                };
                const timer = setTimeout(done, 4000);
                link.addEventListener('load', done, { once: true });
                link.addEventListener('error', done, { once: true });
                signal?.addEventListener('abort', done, { once: true });
            })));
        }
        async function ensureSharedChat(parsedDoc) {
            if (!chatHost) return;
            const docRoot = parsedDoc?.querySelector('.comparison-approval-document');
            const patternId = Number(docRoot?.dataset.patternId || manifest?.vehicle_id);
            if (!patternId) return;

            if (sharedChatPatternId === patternId && sharedChatMountPromise) {
                await sharedChatMountPromise;
                if (sharedChatPatternId === patternId && (sharedChat || chatRecoveryPromise)) {
                    chatHost.hidden = false;
                    if (approvalPanel) approvalPanel.dataset.hasChat = 'true';
                    return;
                }
            }

            if (sharedChatPatternId === patternId && (sharedChat || chatRecoveryPromise)) {
                chatHost.hidden = false;
                if (approvalPanel) approvalPanel.dataset.hasChat = 'true';
                return;
            }

            destroySharedChat();

            if (!chatHost.shadowRoot) {
                sharedChatRoot = chatHost.attachShadow({mode: 'open'});
            } else {
                sharedChatRoot = chatHost.shadowRoot;
            }
            sharedChatRoot.replaceChildren();

            const userId = Number(docRoot?.dataset.userId || 0);
            const canSendText = docRoot?.dataset.canSendText !== '0';
            const canSendVoice = docRoot?.dataset.canSendVoice !== '0';
            const canViewChat = docRoot?.dataset.canViewChat !== '0';
            const expectedContract = docRoot?.dataset.chatContract || EXPECTED_CHAT_CONTRACT;
            const chatCssUrl = safeAssetUrl(docRoot?.dataset.patternChatCss, '/static/management/css/pattern_chat.css?v=20261201-bug015a');

            const fontAwesomeLink = node('link');
            fontAwesomeLink.rel = 'stylesheet';
            fontAwesomeLink.href = '/static/vendor/fontawesome/css/all.min.css';

            const chatCssLink = node('link');
            chatCssLink.rel = 'stylesheet';
            chatCssLink.href = chatCssUrl;

            const container = node('div', 'comparison-pattern-chat-container');
            container.dataset.patternId = String(patternId);
            container.dataset.userId = String(userId);
            if (expectedContract) container.dataset.chatContract = expectedContract;

            const regionB = parsedDoc?.querySelector('#patternChatMiddleRegion');
            const regionC = parsedDoc?.querySelector('#patternChatBottomRegion');
            if (regionB) container.append(regionB.cloneNode(true));
            if (regionC) container.append(regionC.cloneNode(true));

            sharedChatPatternId = patternId;
            sharedChatScope = workspaceScope();
            const activeScope = sharedChatScope;
            const mountToken = openToken;
            chatHost.hidden = true;
            if (approvalPanel) approvalPanel.dataset.hasChat = 'false';

            sharedChatRoot.append(fontAwesomeLink, chatCssLink);
            const mountPromise = waitForShadowStylesheets([fontAwesomeLink, chatCssLink], activeScope.signal);
            sharedChatMountPromise = mountPromise;

            try {
                await mountPromise;
                if (!dialog.open || mountToken !== openToken || sharedChatPatternId !== patternId || activeScope.signal.aborted) {
                    return;
                }
                sharedChatRoot.append(container);

                const initOpts = {
                    patternId,
                    userId,
                    canSendText,
                    canSendVoice,
                    canViewChat,
                    chatContract: expectedContract,
                };
                if (isCompatibleChatInit(expectedContract)) {
                    sharedChat = window.fabroInitPatternChat(sharedChatRoot, activeScope, initOpts);
                } else {
                    // Prevent pre-BUG-015 or incompatible chat controllers from initializing broken or auto-uploading Stop controls.
                    const compatToken = openToken;
                    const bottomRegion = sharedChatRoot.querySelector('#patternChatBottomRegion');
                    const savedFooterChildren = bottomRegion ? Array.from(bottomRegion.childNodes) : null;
                    renderChatCompatibilityNotice('Updating chat controls…');
                    ensureCompatibleChatController(docRoot, expectedContract).then(ready => {
                        if (!dialog.open || compatToken !== openToken || sharedChatPatternId !== patternId || activeScope.signal.aborted || sharedChat) return;
                        if (ready) {
                            sharedChatRoot.querySelector('[data-chat-compat-notice]')?.remove();
                            if (bottomRegion && savedFooterChildren) bottomRegion.replaceChildren(...savedFooterChildren);
                            sharedChat = window.fabroInitPatternChat(sharedChatRoot, activeScope, initOpts);
                        } else {
                            renderChatCompatibilityNotice('Chat scripts are out of date on this page. Please refresh the page (Ctrl+F5) to enable voice recording.');
                        }
                    });
                }
                chatHost.hidden = false;
                if (approvalPanel) approvalPanel.dataset.hasChat = 'true';
            } finally {
                if (sharedChatMountPromise === mountPromise) {
                    sharedChatMountPromise = null;
                }
            }
        }
        async function mountWorkspace(entry, html) {
            const parsed = new DOMParser().parseFromString(html, 'text/html');
            const documentRoot = parsed.querySelector('.comparison-approval-document');
            if (!documentRoot || Number(documentRoot.dataset.designId) !== entry.id) throw new Error('Invalid approval record');

            if (chatHost) {
                const chatReady = ensureSharedChat(parsed);
                documentRoot.querySelector('#patternChatMiddleRegion')?.remove();
                documentRoot.querySelector('#patternChatBottomRegion')?.remove();
                const links = Array.from(parsed.querySelectorAll('link[rel="stylesheet"]')).map(l => l.cloneNode(true));
                const placeholder = entry.root.querySelector('.comparison-approval-empty');
                entry.root.replaceChildren(...links, ...(placeholder ? [placeholder] : []));
                await Promise.all([
                    chatReady,
                    waitForShadowStylesheets(links, entry.scope.signal),
                ]);
                if (entry.scope.signal.aborted || !entry.host.isConnected) return;
                placeholder?.remove();
                entry.root.append(documentRoot);
                if (window.fabroInitReviewVoice) entry.voice = window.fabroInitReviewVoice(entry.root, entry.scope);
                if (window.fabroInitDesignReview) window.fabroInitDesignReview(documentRoot, entry.scope, entry.voice);
                entry.chat = sharedChat;
            } else {
                const links = Array.from(parsed.querySelectorAll('link[rel="stylesheet"]')).map(l => l.cloneNode(true));
                const voiceData = parsed.querySelector('#design-review-voice-notes')?.cloneNode(true);
                const placeholder = entry.root.querySelector('.comparison-approval-empty');
                entry.root.replaceChildren(...links, ...(placeholder ? [placeholder] : []));
                await waitForShadowStylesheets(links, entry.scope.signal);
                if (entry.scope.signal.aborted || !entry.host.isConnected) return;
                placeholder?.remove();
                entry.root.append(documentRoot);
                if (voiceData) entry.root.append(voiceData);
                const docRoot = entry.root.querySelector('.comparison-approval-document');
                if (window.fabroInitReviewVoice) entry.voice = window.fabroInitReviewVoice(entry.root, entry.scope);
                if (window.fabroInitDesignReview) window.fabroInitDesignReview(docRoot, entry.scope, entry.voice);
                const fallbackContract = docRoot?.dataset.chatContract || EXPECTED_CHAT_CONTRACT;
                if (isCompatibleChatInit(fallbackContract)) {
                    entry.chat = window.fabroInitPatternChat(entry.root, entry.scope, {
                        patternId: Number(docRoot.dataset.patternId),
                        userId: Number(docRoot.dataset.userId),
                        designId: entry.id,
                        chatContract: fallbackContract,
                    });
                }
            }
            entry.scope.listen(entry.root, 'click', event => {
                const resetBtn = event.target.closest('[data-reset-stage-btn]');
                if (resetBtn) {
                    const resetModal = entry.root.querySelector('[data-reset-confirm-dialog]');
                    const resetForm = resetModal?.querySelector('[data-reset-confirm-form]');
                    if (!resetModal || !resetForm) return;
                    const stage = resetBtn.dataset.resetStageBtn || '';
                    const stageLabel = resetBtn.dataset.resetStageLabel || stage.toUpperCase();
                    resetForm.querySelector('[data-reset-input-stage]').value = stage;
                    resetForm.querySelector('[data-reset-input-cycle]').value = resetBtn.dataset.resetCycle || '';
                    resetForm.querySelector('[data-reset-input-status]').value = resetBtn.dataset.resetCurrentStatus || '';
                    resetForm.querySelector('[data-reset-input-decided-at]').value = resetBtn.dataset.resetDecidedAt || '';
                    const reasonInput = resetForm.querySelector('[name="reason"]');
                    if (reasonInput) reasonInput.value = '';
                    const titleEl = resetModal.querySelector('[data-reset-dialog-title]');
                    const bodyEl = resetModal.querySelector('[data-reset-dialog-body]');
                    if (titleEl) titleEl.textContent = `Reset ${stageLabel} decision?`;
                    if (bodyEl) bodyEl.textContent = `${stageLabel} will return to Pending for a fresh decision. Other stage decisions and revision history remain unchanged.`;
                    const submitBtn = resetForm.querySelector('[data-reset-submit]');
                    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = 'Reset to Pending'; }
                    resetModal.hidden = false;
                    reasonInput?.focus();
                    return;
                }
                const resetDialogEl = entry.root.querySelector('[data-reset-confirm-dialog]');
                if (resetDialogEl && !resetDialogEl.hidden && (event.target.closest('[data-reset-cancel]') || event.target === resetDialogEl)) {
                    resetDialogEl.hidden = true;
                }
            });
            entry.scope.listen(entry.root, 'submit', event => {
                if (event.target.matches?.('[data-reset-confirm-form]')) { resetDecision(event, entry); return; }
                saveReview(event, entry);
            });
        }
        function populateVoice(entry, host, source) {
            const notes = JSON.parse(source.querySelector('#design-review-voice-notes')?.textContent || '[]');
            if (entry.voice?.populateHistory) { entry.voice.populateHistory(host, notes); return; }
            host.querySelectorAll('[data-review-voice-history]').forEach(target => entry.voice?.appendBubbles(target,
                notes.filter(note => String(note.cycle) === target.dataset.approvalCycle && !note.is_reset_archived && (!target.dataset.reviewStage || target.dataset.reviewStage === note.stage))));
        }
        async function resetDecision(event, entry) {
            const form = event.target;
            if (event.defaultPrevented || !form.matches?.('[data-reset-confirm-form]')) return;
            event.preventDefault();
            if (entry.submitting) return;
            const docRoot = entry.root.querySelector('.comparison-approval-document');
            const resetUrl = docRoot?.dataset.resetUrl || `/api/design-images/${entry.id}/reset-stage/`;
            const csrfToken = form.querySelector('[name="csrfmiddlewaretoken"]')?.value || '';
            const resetModal = entry.root.querySelector('[data-reset-confirm-dialog]');
            const submitBtn = form.querySelector('[data-reset-submit]');
            const cancelBtn = form.querySelector('[data-reset-cancel]');
            const prevLabel = submitBtn?.textContent || 'Reset to Pending';
            entry.submitting = true; dialog.dataset.reviewSaving = 'true';
            if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = 'Resetting…'; }
            if (cancelBtn) cancelBtn.disabled = true;
            try {
                const payload = {
                    stage: form.querySelector('[data-reset-input-stage]')?.value || '',
                    expected_cycle: form.querySelector('[data-reset-input-cycle]')?.value || '',
                    expected_stage_status: form.querySelector('[data-reset-input-status]')?.value || '',
                    expected_decided_at: form.querySelector('[data-reset-input-decided-at]')?.value || '',
                    reason: form.querySelector('[name="reason"]')?.value || '',
                };
                const resp = await fetch(resetUrl, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
                    body: JSON.stringify(payload),
                    credentials: 'same-origin',
                    cache: 'no-store',
                    signal: entry.scope.signal,
                });
                const result = await resp.json().catch(() => ({}));
                if (!resp.ok || result.status !== 'success') throw new Error(result.message || result.error || 'Approval decision could not be reset. Please retry.');
                if (resetModal) resetModal.hidden = true;
                const pageResp = await fetch(entry.url, { credentials: 'same-origin', cache: 'no-store', signal: entry.scope.signal });
                if (!pageResp.ok || new URL(pageResp.url).pathname !== `/design-approvals/${entry.id}/`) throw new Error('Unable to refresh approval workspace.');
                const fresh = new DOMParser().parseFromString(await pageResp.text(), 'text/html');
                if (entry.scope.signal.aborted) return;
                const freshRoot = fresh.querySelector('.comparison-approval-document');
                if (!freshRoot || Number(freshRoot.dataset.designId) !== entry.id) throw new Error('Invalid approval record');
                const oldTop = entry.root.querySelector('.comparison-approval-top-region');
                const newTop = freshRoot.querySelector('.comparison-approval-top-region');
                if (oldTop && newTop) {
                    oldTop.replaceWith(newTop);
                    populateVoice(entry, newTop, fresh);
                }
                feedback(entry, result.message || 'Stage approval decision reset to Pending.', 'success');
                document.dispatchEvent(new CustomEvent('fabro:design-review-saved', { detail: { imageId: entry.id, vehicleId: manifest?.vehicle_id } }));
                try { await refreshManifest({ signal: entry.scope.signal }); }
                catch (_refreshFailure) { /* Saved reset remains authoritative. */ }
            } catch (failure) {
                if (resetModal) resetModal.hidden = true;
                if (!entry.scope.signal.aborted) feedback(entry, failure.message || 'Approval decision could not be reset. Please retry.');
            } finally {
                entry.submitting = false; dialog.dataset.reviewSaving = 'false';
                if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = prevLabel; }
                if (cancelBtn) cancelBtn.disabled = false;
            }
        }
        async function saveReview(event, entry) {
            const form = event.target;
            if (event.defaultPrevented || !form.matches('.review-decision-form')) return;
            event.preventDefault();
            if (entry.submitting) return;
            entry.submitting = true; dialog.dataset.reviewSaving = 'true';
            const body = new FormData(form);
            if (event.submitter?.name) body.set(event.submitter.name, event.submitter.value);
            const stage = (body.get('stage') || form.querySelector('[name="stage"]:checked')?.value || '').toString();
            form.setAttribute('aria-busy', 'true');
            const buttons = Array.from(form.querySelectorAll('button[type="submit"]'));
            const labels = buttons.map(button => button.innerHTML);
            buttons.forEach(button => { button.disabled = true; button.textContent = 'Saving…'; });
            try {
                const response = await fetch(entry.url, {method: 'POST', body, credentials: 'same-origin', cache: 'no-store', signal: entry.scope.signal});
                if (!response.ok || new URL(response.url).pathname !== `/design-approvals/${entry.id}/`) throw new Error('Review unavailable. Check your access and try again.');
                const html = await response.text(), fresh = new DOMParser().parseFromString(html, 'text/html');
                if(entry.scope.signal.aborted)return;
                const error = fresh.querySelector('[data-review-feedback*="error"]');
                if (error) throw new Error(error.textContent);
                const freshRoot = fresh.querySelector('.comparison-approval-document');
                if (!freshRoot || Number(freshRoot.dataset.designId) !== entry.id) throw new Error('Invalid approval record');

                // Update top approval region (Region A) while keeping Chat (Region B) and Input (Region C) live
                const oldTop = entry.root.querySelector('.comparison-approval-top-region');
                const newTop = freshRoot.querySelector('.comparison-approval-top-region');
                if (oldTop && newTop) {
                    oldTop.replaceWith(newTop);
                } else {
                    const oldPanel = entry.root.querySelector(`[data-review-panel="${stage}"]`), newPanel = freshRoot.querySelector(`[data-review-panel="${stage}"]`);
                    if (newPanel && oldPanel) {
                        entry.voice?.resetWithin(oldPanel);
                        oldPanel.replaceChildren(...Array.from(newPanel.childNodes));
                        oldPanel.dataset.stageStatus = newPanel.dataset.stageStatus;
                    }
                    const oldHeading = entry.root.querySelector('.workspace-approval-heading'), newHeading = freshRoot.querySelector('.workspace-approval-heading');
                    if (oldHeading && newHeading) oldHeading.replaceWith(newHeading);
                }

                feedback(entry, fresh.querySelector('[data-review-feedback*="success"]')?.textContent || 'Your review decision has been recorded.', 'success');
                document.dispatchEvent(new CustomEvent('fabro:design-review-saved',{detail:{imageId:entry.id,vehicleId:manifest?.vehicle_id}}));
                try { await refreshManifest({signal:entry.scope.signal}); }
                catch (_refreshFailure) { /* The saved review remains authoritative if metadata refresh fails. */ }
            } catch (failure) {
                if (!entry.scope.signal.aborted) feedback(entry, failure.message || 'Review could not be saved. Please retry.');
            } finally {
                entry.submitting = false; dialog.dataset.reviewSaving = 'false';
                delete form.dataset.voiceSubmitting; form.removeAttribute('aria-busy');
                buttons.forEach((button, index) => { button.disabled = false; button.innerHTML = labels[index]; });
            }
        }
        async function updateApproval() {
            if (currentApproval) { currentApproval.scroll = approvalPanel.scrollTop; currentApproval.voice?.suspendWithin(currentApproval.root); }
            currentApproval = null;
            for (const entry of approvalEntries.values()) entry.host.hidden = true;
            reviewHost.querySelector('[data-approval-placeholder]')?.remove();
            const file = panels.upload.model.current();
            if (!file?.workspace_url) {
                const canViewChat = !window.fabroActivityAllowed ||
                    window.fabroActivityAllowed('design.chat_view');
                if (sharedChat) sharedChat.updateAccess?.();
                if (chatHost) chatHost.hidden = !(sharedChat && canViewChat);
                if (approvalPanel) approvalPanel.dataset.hasChat =
                    String(Boolean(sharedChat && canViewChat));
                const empty = node('div', 'comparison-approval-empty'); empty.dataset.approvalPlaceholder = '';
                empty.append(node('h2', '', manifest?.approval_heading || 'Approval Details'), node('p', '', !file ? 'No designer uploads available' : 'Review details are not available for this account.'));
                if (file?.approval_label) empty.append(node('span', `comparison-status-badge ${file.approval_status}`, file.approval_label));
                reviewHost.append(empty); approvalPanel.scrollTop = 0; return;
            }
            let entry = approvalEntries.get(file.id);
            if (entry) {
                entry.host.hidden = false;
                currentApproval = entry;
                approvalPanel.scrollTop = entry.scroll || 0;
                if (chatHost && (sharedChat || chatRecoveryPromise)) chatHost.hidden = false;
                return;
            }
            const host = node('div'); host.dataset.approvalFile = file.id; reviewHost.append(host);
            entry = {id: file.id, url: workspaceUrl(file), host, root: host.attachShadow({mode: 'open'}), scope: workspaceScope(), scroll: 0, submitting: false, signature:signature(file)};
            approvalEntries.set(file.id, entry); currentApproval = entry; approvalPanel.scrollTop = 0;
            entry.root.append(node('p', 'comparison-approval-empty', 'Loading approval workspace…'));
            try {
                const response = await fetch(entry.url, {credentials: 'same-origin', cache: 'no-store', signal: entry.scope.signal});
                if (!response.ok || new URL(response.url).pathname !== `/design-approvals/${entry.id}/`) throw new Error('Approval workspace unavailable. Your access may have changed.');
                const html = await response.text();
                if (entry.scope.signal.aborted) return;
                await mountWorkspace(entry, html);
            } catch (failure) {
                if (entry.scope.signal.aborted) return;
                entry.root.replaceChildren(node('p', '', failure.message));
                const retry = node('button', '', 'Retry approval workspace'); entry.root.append(retry);
                entry.scope.listen(retry, 'click', () => { entry.scope.dispose(); entry.host.remove(); approvalEntries.delete(entry.id); currentApproval = null; updateApproval(); });
            }
        }
        function clearApprovals() {
            destroySharedChat();
            for (const entry of approvalEntries.values()) entry.scope.dispose();
            approvalEntries.clear(); currentApproval = null; reviewHost.replaceChildren();
        }
        function selectFile(p, index, manual=true) {
            if (p.side === 'upload' && currentApproval?.submitting) return;
            if (p.side === 'upload' && manual) selectionRevision++;
            p.model.select(index); loadPanel(p);
            if (innerWidth <= 900) setMobile(p.side); else active(p.side);
            metadata();
            const thumb = p.carousel.querySelector(`[data-file-index="${p.model.index}"]`);
            thumb?.scrollIntoView({ block: 'nearest', inline: 'center', behavior: 'instant' });
            if (p.side === 'upload') updateApproval();
        }
        function carousel(p) {
            const strip = p.carousel.querySelector('[data-carousel-strip]'); strip.replaceChildren();
            p.carousel.querySelector('[data-carousel-count]').textContent = `(${p.model.files.length})`;
            p.model.files.forEach((file, index) => {
                const button = node('button'); button.type = 'button'; button.dataset.fileIndex = index;
                button.setAttribute('aria-label', file.title); button.title = file.title; button.setAttribute('aria-pressed', 'false');
                if (file.thumbnail) {
                    const img = node('img'); img.src = privateUrl(file, 'thumbnail'); img.alt = file.title; img.loading = 'lazy';
                    img.onerror = () => { img.remove(); button.append(node('span', '', file.extension || 'Image')); }; button.append(img);
                } else button.append(node('span', '', file.type === 'pdf' ? '▤ PDF' : file.type === 'image' ? '▧ Image' : '▤ ' + file.extension));
                strip.append(button);
            });
            if (!p.model.files.length) strip.append(node('span', '', 'No files'));
        }
        function redraw(p) { if (p.model.current()?.type === 'pdf') renderPdf(p); else paintImage(p); }
        function fit(p) { p.model.fit(); p.stage.scrollTop = p.stage.scrollLeft = 0; redraw(p); updateControls(p); }
        function zoom(p, factor) { p.model.zoom(factor, p.model.current()?.type === 'pdf'); redraw(p); updateControls(p); }
        function resize() {
            for (const p of Object.values(panels)) { cancelAnimationFrame(p.frame); p.frame = requestAnimationFrame(() => { if (dialog.open) redraw(p); }); }
        }
        function split() { dialog.dataset.panelFocus = ''; resize(); }
        function setMobile(side) {
            if (dialog.dataset.panelFocus && dialog.dataset.panelFocus !== side) dialog.dataset.panelFocus = '';
            dialog.dataset.mobileSide = side;
            dialog.querySelectorAll('[data-mobile-side]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.mobileSide === side)));
            if (panels[side]) active(side); resize();
        }
        async function open(id, source) {
            if (!/^\d+$/.test(String(id))) return;
            if (dialog.open && !close()) return;
            opener = source || document.activeElement;
            restore = { x: scrollX, y: scrollY, style: { position: document.body.style.position, top: document.body.style.top, left: document.body.style.left, width: document.body.style.width, overflow: document.body.style.overflow } };
            document.body.append(dialog); Object.assign(document.body.style, { position: 'fixed', top: `-${scrollY}px`, left: '0', width: '100%', overflow: 'hidden' });
            document.querySelectorAll('audio[data-review-voice-audio]').forEach(audio => audio.pause());
            dialog.showModal(); dialog.dataset.panelFocus = ''; manifest = null; pendingUpload=null; information.replaceChildren(); dialog.querySelector('[data-comparison-identity]').textContent=''; selectionRevision++;
            notice.textContent = 'Loading comparison…'; notice.hidden = false;
            setMobile('upload'); viewportHeight();
            for (const p of Object.values(panels)) { clearPanel(p); p.model = new ComparisonPanelState(); carousel(p); loadPanel(p); }
            clearApprovals(); updateApproval(); dialog.querySelector('[data-comparison-action="close"]').focus();
            const token = ++openToken; request = new AbortController();
            try {
                const response = await fetch(`/api/design-images/${id}/comparison/`, { signal: request.signal, credentials: 'same-origin', cache: 'no-store', headers: {Accept: 'application/json'} });
                if (response.redirected || !response.ok) throw new Error('Comparison unavailable');
                const data = await response.json();
                if (token !== openToken || !dialog.open) return;
                const selection = comparisonSelection(data, id);
                if (sharedChatPatternId && data.vehicle_id !== sharedChatPatternId) destroySharedChat();
                manifest = data; manifestReadAt=Date.now(); notice.hidden = true;
                panels.reference.model = new ComparisonPanelState(data.references); panels.upload.model = new ComparisonPanelState(data.uploads);
                carousel(panels.reference); carousel(panels.upload);
                selectFile(panels.reference, selection.reference, false); selectFile(panels.upload, selection.upload, false);
                setMobile(selection.side);
                sync.wake();
                const upload=pendingUpload;pendingUpload=null;
                if(upload && uploadInContext(upload,data))await refreshManifest({uploadedId:Number(upload.imageId)});
            } catch (failure) {
                if (token === openToken && dialog.open && failure.name !== 'AbortError') { notice.textContent = 'Comparison unavailable. The file may be missing or your access may have changed.'; notice.hidden = false; }
            }
        }
        function close(force = false) {
            if (!force && Array.from(approvalEntries.values()).some(entry => entry.submitting)) { notice.textContent = 'Your review is being saved. Please wait.'; notice.hidden = false; return false; }
            if (!force && (Array.from(approvalEntries.values()).some(dirty) || sharedChat?.hasDraft?.()) && !window.confirm('Discard unsaved comparison review or chat drafts?')) return false;
            openToken++; request?.abort(); request = null;
            clearApprovals();
            for (const p of Object.values(panels)) { clearPanel(p); p.model = new ComparisonPanelState(); p.carousel.querySelector('[data-carousel-strip]').replaceChildren(); }
            if (document.fullscreenElement === dialog) document.exitFullscreen().catch(() => {});
            if (dialog.open) dialog.close();
            if (restore) { Object.assign(document.body.style, restore.style); window.scrollTo({ left: restore.x, top: restore.y, behavior: 'instant' }); restore = null; }
            if (home.isConnected) home.after(dialog); else dialog.remove();
            if (opener?.isConnected) opener.focus({preventScroll: true}); manifest = null;
            dialog.style.removeProperty('--comparison-height'); sync.wake();
            document.dispatchEvent(new CustomEvent('fabro:comparison-closed')); return true;
        }
        function escape() {
            const activeReset = currentApproval?.root?.querySelector('[data-reset-confirm-dialog]:not([hidden])');
            if (activeReset) { activeReset.hidden = true; return; }
            if (document.fullscreenElement === dialog) document.exitFullscreen().catch(() => {}); else if (dialog.dataset.panelFocus) split(); else close();
        }
        scope.listen(dialog, 'cancel', event => { event.preventDefault(); escape(); });
        scope.listen(document, 'click', event => { const source = event.target.closest('[data-design-comparison]'); if (source && !source.disabled) { event.preventDefault(); open(source.dataset.designComparison, source); } });
        scope.listen(dialog, 'click', event => {
            const action = event.target.closest('[data-comparison-action]')?.dataset.comparisonAction;
            if (action === 'close') close();
            if (action === 'fit') Object.values(panels).forEach(fit);
            if (action === 'split') split();
            if (action === 'fullscreen') {
                const token = openToken;
                const operation = document.fullscreenElement === dialog ? document.exitFullscreen() : dialog.requestFullscreen?.();
                operation?.then(() => { if ((!dialog.open || token !== openToken) && document.fullscreenElement === dialog) return document.exitFullscreen(); })
                    .catch(() => { if (dialog.open && token === openToken) { notice.textContent = 'Browser fullscreen is unavailable. The full-viewport viewer is still available.'; notice.hidden = false; } });
            }
            const mobile = event.target.closest('[data-mobile-side]'); if (mobile) setMobile(mobile.dataset.mobileSide);
        });
        scope.listen(dialog, 'focusin', event => {
            const container = event.target.closest('[data-comparison-panel], [data-comparison-carousel]');
            if (container) active(container.dataset.comparisonPanel || container.dataset.comparisonCarousel);
        });
        scope.listen(dialog, 'keydown', event => {
            event.stopPropagation();
            if (event.key === 'Escape') { event.preventDefault(); escape(); return; }
            if (event.altKey || event.ctrlKey || event.metaKey || event.target.matches('select, input, textarea, audio')) return;
            const carouselRoot = event.target.closest('[data-comparison-carousel]');
            const panelRoot = event.target.closest('[data-comparison-panel]');
            const p = carouselRoot ? panels[carouselRoot.dataset.comparisonCarousel] : panelRoot ? panels[panelRoot.dataset.comparisonPanel] : null;
            if (!p) return;
            if (carouselRoot && ['ArrowLeft', 'ArrowRight'].includes(event.key)) { event.preventDefault(); selectFile(p, p.model.index + (event.key === 'ArrowRight' ? 1 : -1)); }
            else if (panelRoot && p.pdf && ['PageDown', 'PageUp', 'ArrowRight', 'ArrowLeft'].includes(event.key)) { event.preventDefault(); p.model.changePage(['PageDown', 'ArrowRight'].includes(event.key) ? 1 : -1, p.pdf.numPages); renderPdf(p); }
            else if (panelRoot && ['+', '=', '-'].includes(event.key)) { event.preventDefault(); zoom(p, event.key === '-' ? 0.8 : 1.25); }
        });
        for (const p of Object.values(panels)) {
            scope.listen(p.carousel, 'click', event => {
                active(p.side); const thumb = event.target.closest('[data-file-index]'); const step = event.target.closest('[data-carousel-step]');
                if (thumb) selectFile(p, Number(thumb.dataset.fileIndex));
                if (step) selectFile(p, p.model.index + Number(step.dataset.carouselStep));
            });
            scope.listen(p.root, 'pointerdown', () => active(p.side));
            scope.listen(p.root, 'click', event => {
                const action = event.target.closest('[data-panel-action]')?.dataset.panelAction;
                if (action === 'previous' || action === 'next') selectFile(p, p.model.index + (action === 'next' ? 1 : -1));
                if (action === 'in') zoom(p, 1.25); if (action === 'out') zoom(p, 0.8); if (action === 'fit') fit(p);
                if (action === 'focus') { dialog.dataset.panelFocus = dialog.dataset.panelFocus === p.side ? '' : p.side; setMobile(p.side); resize(); }
                if (action === 'retry') loadPanel(p);
                if ((action === 'pdf-next' || action === 'pdf-previous') && p.pdf) { p.model.changePage(action === 'pdf-next' ? 1 : -1, p.pdf.numPages); renderPdf(p); }
            });
            scope.listen(p.stage, 'wheel', event => {
                if (p.model.current()?.type === 'image' || event.ctrlKey) { event.preventDefault(); zoom(p, event.deltaY < 0 ? 1.1 : 1 / 1.1); }
            }, {passive: false});
            scope.listen(p.stage, 'dblclick', () => { if (p.model.current()?.type === 'image') zoom(p, p.model.scale > 1 ? 1 / p.model.scale : 2); });
            function baseline() {
                const points = Array.from(p.pointers.values());
                if (!points.length) { p.gesture = null; return; }
                p.gesture = { cx: points.reduce((n, point) => n + point.x, 0) / points.length, cy: points.reduce((n, point) => n + point.y, 0) / points.length,
                    distance: points.length > 1 ? Math.hypot(points[1].x - points[0].x, points[1].y - points[0].y) : 0,
                    x: p.model.x, y: p.model.y, scale: p.model.scale, left: p.stage.scrollLeft, top: p.stage.scrollTop };
            }
            scope.listen(p.stage, 'pointerdown', event => {
                if (event.button !== 0 || event.target.closest('button, a') || !['image', 'pdf'].includes(p.model.current()?.type)) return;
                event.preventDefault(); p.stage.setPointerCapture(event.pointerId); p.pointers.set(event.pointerId, {x: event.clientX, y: event.clientY}); baseline();
            });
            scope.listen(p.stage, 'pointermove', event => {
                if (!p.pointers.has(event.pointerId) || !p.gesture) return;
                p.pointers.set(event.pointerId, {x: event.clientX, y: event.clientY}); const points = Array.from(p.pointers.values()), gesture = p.gesture;
                const cx = points.reduce((n, point) => n + point.x, 0) / points.length, cy = points.reduce((n, point) => n + point.y, 0) / points.length;
                if (points.length > 1 && gesture.distance) {
                    const ratio = Math.hypot(points[1].x - points[0].x, points[1].y - points[0].y) / gesture.distance;
                    p.model.scale = gesture.scale; p.model.zoom(ratio, p.model.current()?.type === 'pdf'); updateControls(p);
                    cancelAnimationFrame(p.frame); p.frame = requestAnimationFrame(() => redraw(p));
                }
                if (p.model.current()?.type === 'image') { p.model.x = gesture.x + cx - gesture.cx; p.model.y = gesture.y + cy - gesture.cy; paintImage(p); }
                else if (points.length === 1) { p.stage.scrollLeft = gesture.left - cx + gesture.cx; p.stage.scrollTop = gesture.top - cy + gesture.cy; }
            });
            for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) scope.listen(p.stage, type, event => { p.pointers.delete(event.pointerId); baseline(); });
            let width = 0, height = 0;
            const observer = new ResizeObserver(() => {
                if (width === p.stage.clientWidth && height === p.stage.clientHeight) return;
                width = p.stage.clientWidth; height = p.stage.clientHeight;
                cancelAnimationFrame(p.frame); p.frame = requestAnimationFrame(() => { if (dialog.open) redraw(p); });
            });
            observer.observe(p.stage); scope.onCleanup(() => observer.disconnect());
        }
        if (!document.fullscreenEnabled || !dialog.requestFullscreen) dialog.querySelector('[data-comparison-action="fullscreen"]').disabled = true;
        window.openDesignComparison = open; window.closeDesignComparison = close;
        try {
            const autoParams = new URLSearchParams(window.location.search);
            if (autoParams.get('comparison') === '1' || autoParams.get('open_chat') === '1') {
                const autoBtn = document.querySelector('[data-design-comparison]');
                if (autoBtn && !autoBtn.disabled && autoBtn.dataset.designComparison) {
                    open(autoBtn.dataset.designComparison, autoBtn);
                }
            }
        } catch (_) {}
        function viewportHeight() {
            if (dialog.open && innerWidth <= 900 && window.visualViewport) dialog.style.setProperty('--comparison-height', `${window.visualViewport.height}px`);
            else dialog.style.removeProperty('--comparison-height');
            resize();
        }
        if (window.visualViewport) scope.listen(window.visualViewport, 'resize', viewportHeight);
        scope.listen(window, 'resize', viewportHeight);
        scope.listen(window, 'pagehide', () => close(true));
        scope.onCleanup(() => { close(true); delete dialog.dataset.initialized; if (window.openDesignComparison === open) { delete window.openDesignComparison; delete window.closeDesignComparison; } });
    });
})();
