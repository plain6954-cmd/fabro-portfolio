/* Refresh only the read-only status fragment; preserve viewer and form drafts. */
(function () {
    window.fabroOnPageLoad(() => {
        const root = document.getElementById('tab-pane-3d-status');
        if (!root) return;
        const scope = window.fabroCreatePageScope();
        let countSeq = 0, fragmentSeq = 0, readAt = Date.now();
        let countAbort = null, fragmentAbort = null, burstTimer = null;
        scope.signal.addEventListener('abort', () => {
            clearTimeout(burstTimer);
            countAbort?.abort();
            fragmentAbort?.abort();
        }, { once: true });

        function initSearchPicker(container = root) {
            const picker = container.querySelector('#status-search-picker');
            const label = container.querySelector('#status-search-field-label');
            const input = container.querySelector('#status-search-input');
            const options = container.querySelector('#status-search-options');
            const hiddenBy = container.querySelector('#status-search-by');
            if (!picker || !label || !options || !hiddenBy) return;

            function togglePicker(open) {
                const show = open ?? !picker.classList.contains('is-suggesting');
                picker.classList.toggle('is-suggesting', show);
                if (input) input.setAttribute('aria-expanded', String(show));
            }

            scope.listen(label, 'click', (e) => {
                e.stopPropagation();
                togglePicker();
            });

            options.querySelectorAll('.search-option').forEach(option => {
                scope.listen(option, 'click', (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    const key = option.dataset.searchBy || 'all';
                    hiddenBy.value = key;
                    const text = option.textContent.trim();
                    label.textContent = text;
                    options.querySelectorAll('.search-option').forEach(btn => btn.classList.toggle('is-active', btn === option));
                    togglePicker(false);
                    if (input) input.focus();
                });
            });

            scope.listen(document, 'click', (e) => {
                if (!picker.contains(e.target)) togglePicker(false);
            });

            scope.listen(picker, 'keydown', (e) => {
                if (e.key === 'Escape') togglePicker(false);
            });
        }

        function updateSubtaskbarCount(countValue) {
            if (countValue === null || countValue === undefined || countValue === '') return;
            const parsed = Number(countValue);
            if (!Number.isFinite(parsed) || parsed < 0) return;
            let badge = document.getElementById('subtaskbar3DStatusCount');
            if (!badge) {
                const btn = document.getElementById('subtaskbarBtn3DStatus');
                if (!btn) return;
                badge = document.createElement('span');
                badge.className = 'subtaskbar-counter-pill';
                badge.id = 'subtaskbar3DStatusCount';
                btn.appendChild(badge);
            }
            badge.textContent = String(Math.trunc(parsed));
        }

        async function refreshCountOnly() {
            if (scope.signal.aborted) return;
            countAbort?.abort();
            countAbort = new AbortController();
            const token = ++countSeq;
            const url = new URL(location.pathname, location.origin);
            url.searchParams.set('status_count', '1');
            let response;
            try {
                response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', signal: countAbort.signal });
            } catch (_err) {
                return;
            }
            if (token !== countSeq || scope.signal.aborted) return;
            if (response.status === 403 || response.status === 401 || response.redirected) {
                document.getElementById('subtaskbar3DStatusCount')?.remove();
                return;
            }
            if (!response.ok) return;
            const data = await response.json().catch(() => null);
            if (token !== countSeq || scope.signal.aborted || !data || typeof data.count !== 'number') return;
            updateSubtaskbarCount(data.count);
        }

        async function refresh(_signal = scope.signal, force = false) {
            if (scope.signal.aborted || !root.getClientRects().length || (!force && root.contains(document.activeElement))) return;
            fragmentAbort?.abort();
            fragmentAbort = new AbortController();
            const token = ++fragmentSeq;
            const url = new URL(location.href);
            url.searchParams.set('subwindow', '3d-status');
            url.searchParams.set('status_fragment', '1');
            const isFiltered = Boolean((url.searchParams.get('status_search') || '').trim());
            const countToken = isFiltered ? null : (++countSeq);
            if (!isFiltered) countAbort?.abort();
            let response;
            try {
                response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', signal: fragmentAbort.signal });
            } catch (_err) {
                return;
            }
            if (token !== fragmentSeq || scope.signal.aborted) return;
            if (response.status === 403 || response.status === 401 || response.redirected) {
                root.textContent = '3D Files is unavailable for your current access.';
                countSeq = Math.max(countSeq + 1, (countToken || 0) + 1);
                countAbort?.abort();
                document.getElementById('subtaskbar3DStatusCount')?.remove();
                return;
            }
            if (!response.ok) return;
            const text = await response.text().catch(() => null);
            if (text === null || token !== fragmentSeq || scope.signal.aborted || !root.getClientRects().length) return;
            const source = new DOMParser().parseFromString(text, 'text/html');
            const old = root.querySelector('.design-status-scroll'), scroll = [old?.scrollLeft || 0, old?.scrollTop || 0];
            root.replaceChildren(...Array.from(source.body.childNodes));
            readAt = Date.now();
            initSearchPicker(root);
            if (!isFiltered) {
                const updatedBadge = root.querySelector('#designStatusCountBadge');
                if (updatedBadge && countToken === countSeq) {
                    updateSubtaskbarCount(updatedBadge.textContent.trim());
                }
            } else {
                refreshCountOnly().catch(() => {});
            }
            const next = root.querySelector('.design-status-scroll');
            if (next) { next.scrollLeft = scroll[0]; next.scrollTop = scroll[1]; }
        }

        initSearchPicker(root);
        const runDataSync = () => {
            if (root.getClientRects().length) {
                if (root.contains(document.activeElement)) {
                    refreshCountOnly().catch(() => {});
                } else {
                    refresh(scope.signal).catch(() => {});
                }
            } else {
                refreshCountOnly().catch(() => {});
            }
        };
        const handleDataChange = () => {
            clearTimeout(burstTimer);
            burstTimer = setTimeout(runDataSync, 60);
        };
        scope.listen(document, 'fabro:design-review-saved', handleDataChange);
        scope.listen(document, 'fabro:designer-uploaded', handleDataChange);
        scope.listen(document, 'fabro:design-file-deleted', handleDataChange);
        scope.listen(document, 'fabro:access-changed', () => {
            clearTimeout(burstTimer);
            if (root.getClientRects().length) {
                refresh(scope.signal, true).catch(() => {});
            } else {
                refreshCountOnly().catch(() => {});
            }
        });
        window.fabroCreateGallerySync({
            root,
            signal: scope.signal,
            canCheck: () => !document.getElementById('designComparisonViewer')?.open,
            check: signal => Date.now() - readAt < 1000 ? true : refresh(signal)
        });
    });
})();
