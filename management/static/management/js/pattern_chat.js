/**
 * Pattern-specific Text and Voice Chat for Design Approval Workspace.
 * Scoped to YearRange (Pattern Master item), shared across revisions and cycles.
 */
(function () {
    'use strict';

    function getCsrfToken() {
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : '';
    }

    function formatTime(seconds) {
        if (!Number.isFinite(seconds) || seconds < 0) return '0:00';
        const mins = Math.floor(seconds / 60);
        const secs = Math.floor(seconds % 60);
        return `${mins}:${secs < 10 ? '0' : ''}${secs}`;
    }

    function formatDateDivider(isoString) {
        if (!isoString) return '';
        const d = new Date(isoString);
        if (isNaN(d.getTime())) return '';
        const day = String(d.getDate()).padStart(2, '0');
        const month = String(d.getMonth() + 1).padStart(2, '0');
        const year = String(d.getFullYear()).slice(-2);
        return `${day}/${month}/${year}`;
    }

    function formatMessageTime(isoString) {
        if (!isoString) return '';
        const d = new Date(isoString);
        if (isNaN(d.getTime())) return '';
        let hours = d.getHours();
        const minutes = String(d.getMinutes()).padStart(2, '0');
        const ampm = hours >= 12 ? 'PM' : 'AM';
        hours = hours % 12;
        hours = hours ? hours : 12;
        return `${hours}:${minutes} ${ampm}`;
    }

    function messageSignature(msg) {
        return JSON.stringify([
            msg.id,
            msg.text || '',
            Boolean(msg.is_edited),
            Boolean(msg.is_deleted),
            msg.voice_url || '',
            msg.voice_duration_ms || 0,
            msg.sender_role || '',
            Boolean(msg.is_own),
            msg.created_at_iso || msg.created_at || '',
        ]);
    }

    function initPatternChat(root, scope, options) {
        const patternId = Number(options?.patternId);
        const currentUserId = Number(options?.userId);
        if (!patternId) return null;

        if (root.__fabroPatternChatController) {
            try { root.__fabroPatternChatController.destroy(); } catch (_) {}
            root.__fabroPatternChatController = null;
        }

        const messagesContainer = root.querySelector('#patternChatMessages');
        const inputRow = root.querySelector('#chatInputRow');
        const textarea = root.querySelector('#chatInputText');
        const actionBtn = root.querySelector('#chatActionBtn');
        const emojiBtn = root.querySelector('#chatEmojiBtn');
        const emojiPopover = root.querySelector('#chatEmojiPopover');
        const composerStatus = root.querySelector('#chatComposerStatus');

        const recordingBar = root.querySelector('#chatRecordingBar');
        const recordingTimer = root.querySelector('#chatRecordingTimer');
        const recordingCancel = root.querySelector('#chatRecordingCancel');
        const recordingStop = root.querySelector('#chatRecordingStop') || root.querySelector('#chatRecordingSend');

        const previewBar = root.querySelector('#chatVoicePreviewBar');
        const previewPlay = root.querySelector('#chatPreviewPlay');
        const previewProgressFill = root.querySelector('#chatPreviewProgressFill');
        const previewSeek = root.querySelector('#chatPreviewSeek');
        const previewTimer = root.querySelector('#chatPreviewTimer');
        const previewDiscard = root.querySelector('#chatPreviewDiscard');
        const previewSend = root.querySelector('#chatPreviewSend');

        if (!messagesContainer) return null;

        let messagesList = [];
        let pollingTimer = null;
        let isFetching = false;
        let isDestroyed = false;
        let stateVersion = 0;
        let hasRenderedInitial = false;
        let activePollController = null;
        let activeUploadController = null;

        let mediaStream = null;
        let mediaRecorder = null;
        let audioChunks = [];
        let trackCleanupFns = [];
        let recordInterval = null;
        let recordSeconds = 0;
        let recordStartedAt = 0;
        // Recording state machine: 'idle' | 'requesting' | 'recording' | 'stopping' | 'preview' | 'sending'
        let recordingState = 'idle';
        let recordingAborted = false;
        let recorderStopFailure = false;

        let previewData = null; // { blob, mimeType, durationMs, objectUrl }
        let previewAudio = null;
        let previewArmTimer = null;
        let isPreviewArming = false;

        let activeAudio = null;
        let activeVoiceBubble = null;

        const MAX_VOICE_SECONDS = 60;
        const MAX_VOICE_BYTES = 5 * 1024 * 1024;
        const POLL_INTERVAL_MS = 3500;
        const VOICE_UPLOAD_TIMEOUT_MS = 30000;
        const RECORDER_STOP_TIMEOUT_MS = 1500;
        const CHAT_CONTRACT_VERSION = 'bug015-voice-preview-v2';

        const hostContract = options?.chatContract || root.querySelector('[data-chat-contract]')?.dataset.chatContract || '';
        const hasVoicePreviewDOM = Boolean(
            recordingBar
            && root.querySelector('#chatRecordingStop')
            && previewBar
            && previewPlay
            && previewDiscard
            && previewSend
        );
        const voiceComposerCompatible = hasVoicePreviewDOM && (!hostContract || hostContract === CHAT_CONTRACT_VERSION);

        function isAllowed(key, fallback = true) {
            if (typeof window.fabroActivityAllowed === 'function') {
                return window.fabroActivityAllowed(key);
            }
            if (key === 'design.chat_send_text' && options?.canSendText !== undefined) return Boolean(options.canSendText);
            if (key === 'design.chat_send_voice' && options?.canSendVoice !== undefined) return Boolean(options.canSendVoice);
            if (key === 'design.chat_view' && options?.canViewChat !== undefined) return Boolean(options.canViewChat);
            return fallback;
        }

        function setComposerStatus(message = '', isError = false) {
            if (!composerStatus) return;
            if (!message) {
                composerStatus.textContent = '';
                composerStatus.classList.remove('is-error');
                composerStatus.hidden = true;
                return;
            }
            composerStatus.textContent = message;
            composerStatus.classList.toggle('is-error', Boolean(isError));
            composerStatus.hidden = false;
        }

        function setIconHtml(el, iconClass) {
            if (!el) return;
            const existing = el.firstElementChild;
            if (existing && existing.tagName === 'I' && el.children.length === 1) {
                if (existing.className !== iconClass) existing.className = iconClass;
                return;
            }
            const i = document.createElement('i');
            i.className = iconClass;
            i.setAttribute('aria-hidden', 'true');
            el.replaceChildren(i);
        }

        function setTextInPlace(el, text) {
            if (!el) return;
            const node = el.firstChild;
            if (node && node.nodeType === Node.TEXT_NODE && el.childNodes.length === 1) {
                if (node.nodeValue !== text) node.nodeValue = text;
                return;
            }
            el.textContent = text;
        }

        function syncComposerUI() {
            const canSendText = isAllowed('design.chat_send_text', true);
            const canSendVoice = isAllowed('design.chat_send_voice', true);
            const canPostAny = canSendText || canSendVoice;

            if (!canPostAny) {
                if (inputRow) inputRow.hidden = true;
                if (recordingBar) recordingBar.hidden = true;
                if (previewBar) previewBar.hidden = true;
                if (emojiPopover) emojiPopover.hidden = true;
                return;
            }

            if (recordingState === 'recording' || recordingState === 'stopping') {
                const stopping = recordingState === 'stopping';
                if (inputRow) inputRow.hidden = true;
                if (emojiPopover) emojiPopover.hidden = true;
                if (previewBar) previewBar.hidden = true;
                if (recordingBar) recordingBar.hidden = false;
                if (recordingCancel) recordingCancel.disabled = stopping;
                if (recordingStop) recordingStop.disabled = stopping;
                return;
            }

            if (recordingState === 'preview' || recordingState === 'sending') {
                const busy = recordingState === 'sending';
                if (inputRow) inputRow.hidden = true;
                if (emojiPopover) emojiPopover.hidden = true;
                if (recordingBar) recordingBar.hidden = true;
                if (previewBar) previewBar.hidden = false;
                if (previewPlay) previewPlay.disabled = busy;
                if (previewSeek) previewSeek.disabled = busy;
                if (previewDiscard) previewDiscard.disabled = busy;
                if (previewSend) {
                    previewSend.disabled = busy || isPreviewArming;
                    setIconHtml(previewSend, busy ? 'fas fa-spinner fa-spin' : 'fas fa-arrow-up');
                }
                return;
            }

            // 'idle' or 'requesting'
            if (recordingBar) recordingBar.hidden = true;
            if (previewBar) previewBar.hidden = true;
            if (inputRow) inputRow.hidden = false;
            if (textarea) {
                textarea.disabled = !canSendText || recordingState === 'requesting';
                textarea.placeholder = canSendText ? 'Type a message…' : 'Text messages disabled';
            }
            if (emojiBtn) emojiBtn.disabled = !canSendText || recordingState === 'requesting';
            updateActionButton();
        }

        function stopFeedPlayback() {
            if (!activeAudio) return;
            try { activeAudio.pause(); } catch (_) {}
            activeAudio = null;
            if (activeVoiceBubble) {
                const prevBtn = activeVoiceBubble.querySelector('.voice-play-btn');
                const prevFill = activeVoiceBubble.querySelector('.voice-progress-fill');
                const prevDur = activeVoiceBubble.querySelector('.voice-duration');
                if (prevBtn) {
                    setIconHtml(prevBtn, 'fas fa-play');
                    prevBtn.setAttribute('aria-pressed', 'false');
                    prevBtn.setAttribute('aria-label', 'Play voice message');
                }
                if (prevFill) prevFill.style.width = '0%';
                if (prevDur && activeVoiceBubble.dataset.durationText) {
                    setTextInPlace(prevDur, activeVoiceBubble.dataset.durationText);
                }
                activeVoiceBubble = null;
            }
        }

        function stopMediaTracksOnly() {
            while (trackCleanupFns.length) {
                const cleanup = trackCleanupFns.pop();
                try { cleanup(); } catch (_) {}
            }
            if (mediaStream) {
                try {
                    mediaStream.getTracks().forEach(track => {
                        try { track.stop(); } catch (_) {}
                    });
                } catch (_) {}
                mediaStream = null;
            }
        }

        function releaseMicrophone() {
            if (recordInterval) {
                clearInterval(recordInterval);
                recordInterval = null;
            }
            if (mediaRecorder) {
                mediaRecorder.ondataavailable = null;
                mediaRecorder.onerror = null;
                if (mediaRecorder.state && mediaRecorder.state !== 'inactive') {
                    try { mediaRecorder.stop(); } catch (_) {}
                }
                mediaRecorder = null;
            }
            stopMediaTracksOnly();
        }

        function releasePreviewResources() {
            if (previewArmTimer) {
                clearTimeout(previewArmTimer);
                previewArmTimer = null;
            }
            isPreviewArming = false;
            if (previewAudio) {
                try { previewAudio.pause(); } catch (_) {}
                try { previewAudio.removeAttribute('src'); previewAudio.load(); } catch (_) {}
                previewAudio = null;
            }
            if (previewData?.objectUrl) {
                try { URL.revokeObjectURL(previewData.objectUrl); } catch (_) {}
            }
            previewData = null;
            if (previewProgressFill) previewProgressFill.style.width = '0%';
            if (previewSeek) {
                previewSeek.value = '0';
                previewSeek.setAttribute('aria-valuetext', '0:00 / 0:00');
            }
            if (previewTimer) previewTimer.textContent = '0:00 / 0:00';
            if (previewPlay) {
                setIconHtml(previewPlay, 'fas fa-play');
                previewPlay.setAttribute('aria-pressed', 'false');
                previewPlay.setAttribute('aria-label', 'Play voice preview');
            }
        }

        function resetVoiceToIdle(clearStatus = false) {
            recordingAborted = true;
            recordingState = 'idle';
            audioChunks = [];
            releaseMicrophone();
            releasePreviewResources();
            if (recordingTimer) recordingTimer.textContent = '0:00';
            if (clearStatus) setComposerStatus('');
            syncComposerUI();
        }

        function startPollingTimer() {
            if (pollingTimer || isDestroyed || !isAllowed('design.chat_view', true)) return;
            pollingTimer = setInterval(() => {
                if (isDestroyed || document.hidden || !messagesContainer.isConnected) return;
                loadMessages(false);
            }, POLL_INTERVAL_MS);
        }

        function stopPollingTimer() {
            if (pollingTimer) {
                clearInterval(pollingTimer);
                pollingTimer = null;
            }
            if (activePollController) {
                try { activePollController.abort(); } catch (_) {}
                activePollController = null;
            }
        }

        function applyPermissions() {
            if (isDestroyed) return;
            const canView = isAllowed('design.chat_view', true);
            const canSendText = isAllowed('design.chat_send_text', true);
            const canSendVoice = isAllowed('design.chat_send_voice', true);

            const middleRegion = root.querySelector('#patternChatMiddleRegion') || messagesContainer.parentElement;
            const bottomRegion = root.querySelector('#patternChatBottomRegion') || inputRow?.parentElement;

            if (!canView) {
                stopPollingTimer();
                resetVoiceToIdle(true);
                stopFeedPlayback();
                if (middleRegion) middleRegion.hidden = true;
                if (bottomRegion) bottomRegion.hidden = true;
                return;
            }

            if (middleRegion) middleRegion.hidden = false;
            if (bottomRegion) bottomRegion.hidden = false;
            startPollingTimer();

            let notice = root.querySelector('.chat-readonly-notice');

            if (!canSendText && !canSendVoice) {
                resetVoiceToIdle(true);
                if (!notice && bottomRegion) {
                    notice = document.createElement('div');
                    notice.className = 'chat-readonly-notice';
                    notice.innerHTML = '<i class="fas fa-lock" aria-hidden="true"></i> Read-only: You do not have permission to post messages.';
                    bottomRegion.append(notice);
                }
                if (notice) notice.hidden = false;
                syncComposerUI();
                return;
            }

            if (notice) notice.hidden = true;
            if (!canSendVoice && recordingState !== 'idle') {
                resetVoiceToIdle(true);
                return;
            }
            if (canSendVoice && !voiceComposerCompatible) {
                setComposerStatus('Chat interface is out of date. Please refresh the page (Ctrl+F5) before recording voice messages.', true);
            }
            syncComposerUI();
        }

        const VOICE_MIME_PREFERENCES = [
            'audio/webm;codecs=opus',
            'audio/webm',
            'audio/mp4;codecs=mp4a.40.2',
            'audio/mp4',
            'audio/aac',
            'audio/ogg;codecs=opus',
            'audio/ogg',
            'audio/wav',
        ];

        function detectSupportedMimeType() {
            if (!window.MediaRecorder || typeof MediaRecorder.isTypeSupported !== 'function') return '';
            return VOICE_MIME_PREFERENCES.find(type => MediaRecorder.isTypeSupported(type)) || '';
        }

        function filenameForMimeType(mimeType) {
            const lower = (mimeType || '').toLowerCase();
            if (lower.includes('mp4') || lower.includes('m4a') || lower.includes('aac')) return 'voice_message.m4a';
            if (lower.includes('ogg') || lower.includes('opus')) return 'voice_message.ogg';
            if (lower.includes('wav')) return 'voice_message.wav';
            return 'voice_message.webm';
        }

        function isNearBottom() {
            if (!messagesContainer) return true;
            return (messagesContainer.scrollHeight - messagesContainer.scrollTop - messagesContainer.clientHeight) < 60;
        }

        function scrollBottom(force = false, wasNearBottom = true) {
            if (!messagesContainer) return;
            if (force || wasNearBottom) {
                messagesContainer.scrollTop = messagesContainer.scrollHeight;
            }
        }

        function updateActionButton() {
            if (!actionBtn || !textarea) return;
            const canSendText = isAllowed('design.chat_send_text', true);
            const canSendVoice = isAllowed('design.chat_send_voice', true);
            const hasText = textarea.value.trim().length > 0;
            const busyRequest = recordingState === 'requesting';

            if (hasText) {
                actionBtn.dataset.mode = 'send';
                actionBtn.title = canSendText ? 'Send message' : 'Text messages disabled';
                actionBtn.setAttribute('aria-label', actionBtn.title);
                actionBtn.disabled = !canSendText || busyRequest;
                setIconHtml(actionBtn, 'fas fa-paper-plane');
            } else {
                actionBtn.dataset.mode = 'mic';
                actionBtn.title = !voiceComposerCompatible
                    ? 'Refresh page to enable voice recording'
                    : (canSendVoice ? 'Record voice note' : 'Voice notes disabled');
                actionBtn.setAttribute('aria-label', actionBtn.title);
                actionBtn.disabled = !canSendVoice || !voiceComposerCompatible || busyRequest;
                setIconHtml(actionBtn, busyRequest ? 'fas fa-spinner fa-spin' : 'fas fa-microphone');
            }
        }

        function adjustTextareaHeight() {
            if (!textarea) return;
            textarea.style.height = 'auto';
            textarea.style.height = Math.min(textarea.scrollHeight, 96) + 'px';
        }

        function populateBubbleBody(bubble, msg) {
            const header = document.createElement('header');
            header.className = 'bubble-header';
            const senderSpan = document.createElement('span');
            senderSpan.className = 'bubble-sender';
            senderSpan.textContent = msg.sender_name || 'User';
            header.append(senderSpan);

            if (msg.sender_role) {
                const roleSpan = document.createElement('span');
                roleSpan.className = `bubble-role-badge role-${(msg.sender_role || '').toLowerCase()}`;
                roleSpan.textContent = msg.sender_role;
                header.append(roleSpan);
            }

            let bodyEl;
            if (msg.is_deleted) {
                bodyEl = document.createElement('div');
                bodyEl.className = 'bubble-content deleted';
                const icon = document.createElement('i');
                icon.className = 'fas fa-ban';
                icon.setAttribute('aria-hidden', 'true');
                const em = document.createElement('em');
                em.textContent = ' This message was deleted';
                bodyEl.append(icon, em);
            } else if (msg.has_voice && msg.voice_url) {
                bodyEl = document.createElement('div');
                bodyEl.className = 'bubble-voice';
                bodyEl.dataset.voiceUrl = msg.voice_url;

                const playBtn = document.createElement('button');
                playBtn.type = 'button';
                playBtn.className = 'voice-play-btn';
                playBtn.setAttribute('aria-label', 'Play voice message');
                playBtn.setAttribute('aria-pressed', 'false');
                setIconHtml(playBtn, 'fas fa-play');

                const track = document.createElement('div');
                track.className = 'voice-waveform-track';
                const fill = document.createElement('div');
                fill.className = 'voice-progress-fill';
                track.append(fill);

                const dur = document.createElement('span');
                dur.className = 'voice-duration';
                const totalSec = msg.voice_duration_ms ? Math.round(msg.voice_duration_ms / 1000) : 0;
                const formatted = formatTime(totalSec);
                dur.textContent = formatted;
                bodyEl.dataset.durationText = formatted;

                bodyEl.append(playBtn, track, dur);
            } else {
                bodyEl = document.createElement('div');
                bodyEl.className = 'bubble-content';
                bodyEl.textContent = msg.text || '';

                if (msg.is_edited) {
                    const editedSpan = document.createElement('span');
                    editedSpan.className = 'bubble-edited';
                    editedSpan.textContent = '(edited)';
                    bodyEl.append(editedSpan);
                }
            }

            const footer = document.createElement('footer');
            footer.className = 'bubble-footer';

            const isOwn = Number(msg.sender_id) === currentUserId || Boolean(msg.is_own);
            if (isOwn && !msg.is_deleted) {
                const actionsDiv = document.createElement('div');
                actionsDiv.className = 'bubble-actions';

                if (!msg.has_voice) {
                    const editBtn = document.createElement('button');
                    editBtn.type = 'button';
                    editBtn.className = 'bubble-action-btn btn-edit';
                    editBtn.title = 'Edit message';
                    editBtn.setAttribute('aria-label', 'Edit message');
                    setIconHtml(editBtn, 'fas fa-pencil-alt');
                    actionsDiv.append(editBtn);
                }

                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'bubble-action-btn btn-delete';
                delBtn.title = 'Delete message';
                delBtn.setAttribute('aria-label', 'Delete message');
                setIconHtml(delBtn, 'fas fa-trash');
                actionsDiv.append(delBtn);

                footer.append(actionsDiv);
            }

            const timeEl = document.createElement('time');
            timeEl.className = 'bubble-time';
            if (msg.created_at_iso) timeEl.dateTime = msg.created_at_iso;
            timeEl.textContent = formatMessageTime(msg.created_at_iso) || msg.created_at_formatted || msg.created_at || '';
            footer.append(timeEl);

            bubble.replaceChildren(header, bodyEl, footer);
        }

        function createBubble(msg, animateEnter = false) {
            const isOwn = Number(msg.sender_id) === currentUserId || Boolean(msg.is_own);
            const bubble = document.createElement('article');
            bubble.className = `chat-bubble ${isOwn ? 'own-message' : 'other-message'}`;
            if (animateEnter) bubble.classList.add('chat-bubble-entering');
            bubble.dataset.messageId = String(msg.id);
            bubble._chatSignature = messageSignature(msg);
            populateBubbleBody(bubble, msg);
            return bubble;
        }

        // Incremental DOM reconciliation: zero mutations or animations when messages haven't changed.
        function renderMessages(newList, forceScroll = false) {
            if (isDestroyed || !isAllowed('design.chat_view', true)) return;
            messagesList = Array.isArray(newList) ? newList : [];
            if (!messagesContainer) return;

            const wasNearBottom = isNearBottom();

            if (messagesList.length === 0) {
                stopFeedPlayback();
                const existingEmpty = messagesContainer.querySelector('.chat-empty-state');
                if (existingEmpty && messagesContainer.children.length === 1) {
                    hasRenderedInitial = true;
                    return;
                }
                const emptyDiv = document.createElement('div');
                emptyDiv.className = 'chat-empty-state';
                const icon = document.createElement('i');
                icon.className = 'far fa-comments';
                icon.setAttribute('aria-hidden', 'true');
                const span = document.createElement('span');
                span.textContent = 'No pattern messages yet. Start the conversation below.';
                emptyDiv.append(icon, span);
                messagesContainer.replaceChildren(emptyDiv);
                hasRenderedInitial = true;
                return;
            }

            // Build desired sequence of date dividers + messages
            const desiredItems = [];
            const seenDividers = new Set();
            let lastDate = '';
            messagesList.forEach(msg => {
                const dateKey = formatDateDivider(msg.created_at_iso || msg.created_at);
                if (dateKey && dateKey !== lastDate) {
                    let divKey = dateKey;
                    if (seenDividers.has(divKey)) divKey = `${dateKey}#${msg.id}`;
                    seenDividers.add(divKey);
                    desiredItems.push({ kind: 'divider', key: divKey, label: dateKey });
                    lastDate = dateKey;
                }
                desiredItems.push({ kind: 'message', key: String(msg.id), msg });
            });

            const existingDividers = new Map();
            const existingBubbles = new Map();
            const toRemove = [];
            Array.from(messagesContainer.children).forEach(child => {
                if (child.classList.contains('chat-date-divider') && child.dataset.dividerKey) {
                    existingDividers.set(child.dataset.dividerKey, child);
                } else if (child.classList.contains('chat-bubble') && child.dataset.messageId) {
                    existingBubbles.set(child.dataset.messageId, child);
                } else {
                    toRemove.push(child);
                }
            });

            const desiredDividerKeys = new Set(desiredItems.filter(i => i.kind === 'divider').map(i => i.key));
            const desiredMessageKeys = new Set(desiredItems.filter(i => i.kind === 'message').map(i => i.key));

            toRemove.forEach(node => node.remove());
            existingDividers.forEach((node, key) => {
                if (!desiredDividerKeys.has(key)) {
                    node.remove();
                    existingDividers.delete(key);
                }
            });
            existingBubbles.forEach((node, key) => {
                if (!desiredMessageKeys.has(key)) {
                    if (activeVoiceBubble && node.contains(activeVoiceBubble)) stopFeedPlayback();
                    node.remove();
                    existingBubbles.delete(key);
                }
            });

            let addedNewMessage = false;
            let cursor = messagesContainer.firstElementChild;

            desiredItems.forEach(item => {
                let node;
                if (item.kind === 'divider') {
                    node = existingDividers.get(item.key);
                    if (!node) {
                        node = document.createElement('div');
                        node.className = 'chat-date-divider';
                        node.dataset.dividerKey = item.key;
                        node.textContent = item.label;
                        existingDividers.set(item.key, node);
                    }
                } else {
                    const msg = item.msg;
                    const sig = messageSignature(msg);
                    node = existingBubbles.get(item.key);
                    if (!node) {
                        node = createBubble(msg, hasRenderedInitial);
                        existingBubbles.set(item.key, node);
                        addedNewMessage = true;
                    } else if (node._chatSignature !== sig) {
                        if (activeVoiceBubble && node.contains(activeVoiceBubble) && (msg.is_deleted || activeVoiceBubble.dataset.voiceUrl !== (msg.voice_url || ''))) {
                            stopFeedPlayback();
                        }
                        node.classList.remove('chat-bubble-entering');
                        const isOwn = Number(msg.sender_id) === currentUserId || Boolean(msg.is_own);
                        node.classList.toggle('own-message', isOwn);
                        node.classList.toggle('other-message', !isOwn);
                        populateBubbleBody(node, msg);
                        node._chatSignature = sig;
                    }
                }

                if (node !== cursor) {
                    messagesContainer.insertBefore(node, cursor);
                } else if (cursor) {
                    cursor = cursor.nextElementSibling;
                }
            });

            hasRenderedInitial = true;
            if (forceScroll || (addedNewMessage && wasNearBottom)) {
                scrollBottom(forceScroll, wasNearBottom);
            }
        }

        function upsertLocalMessage(msg, forceScroll = false) {
            stateVersion++;
            const idx = messagesList.findIndex(m => Number(m.id) === Number(msg.id));
            if (idx === -1) {
                messagesList = [...messagesList, msg];
            } else {
                messagesList = messagesList.map((m, i) => (i === idx ? msg : m));
            }
            renderMessages(messagesList, forceScroll);
        }

        // Fetch messages from backend cleanly guarded against stale or overlapping responses
        async function loadMessages(forceScroll = false) {
            if (isDestroyed || !isAllowed('design.chat_view', true)) return;
            if (isFetching) return;
            isFetching = true;
            const requestVersion = stateVersion;
            const controller = new AbortController();
            activePollController = controller;
            try {
                const res = await fetch(`/api/patterns/${patternId}/chat/`, {
                    credentials: 'same-origin',
                    cache: 'no-store',
                    signal: controller.signal,
                });
                if (!res.ok || isDestroyed || scope?.signal?.aborted || !messagesContainer.isConnected) return;
                const data = await res.json();
                if (isDestroyed || scope?.signal?.aborted || !messagesContainer.isConnected) return;
                if (requestVersion !== stateVersion) return;
                if ((data.success || data.status === 'success') && Array.isArray(data.messages)) {
                    renderMessages(data.messages, forceScroll);
                }
            } catch (_) {
                // Keep existing DOM intact on aborted or transient offline polls
            } finally {
                if (activePollController === controller) activePollController = null;
                isFetching = false;
            }
        }

        // Send text message
        async function sendTextMessage() {
            if (!textarea || !isAllowed('design.chat_send_text', true)) return;
            if (recordingState !== 'idle') return;
            const text = textarea.value.trim();
            if (!text) return;

            actionBtn.disabled = true;
            try {
                const body = new FormData();
                body.set('message', text);
                body.set('csrfmiddlewaretoken', getCsrfToken());

                const res = await fetch(`/api/patterns/${patternId}/chat/send-text/`, {
                    method: 'POST',
                    body,
                    credentials: 'same-origin',
                });
                const data = await res.json().catch(() => ({}));
                if (isDestroyed) return;
                if (res.ok && (data.success || data.status === 'success') && data.message) {
                    textarea.value = '';
                    adjustTextareaHeight();
                    if (emojiPopover) emojiPopover.hidden = true;
                    setComposerStatus('');
                    upsertLocalMessage(data.message, true);
                } else {
                    setComposerStatus(data.message || data.error || 'Could not send message.', true);
                }
            } catch (_) {
                if (!isDestroyed) setComposerStatus('Network error while sending message.', true);
            } finally {
                if (!isDestroyed) updateActionButton();
            }
        }

        function syncPreviewPlaybackUI() {
            if (!previewData) return;
            const fallbackSec = previewData.durationMs ? previewData.durationMs / 1000 : 0;
            const rawDur = previewAudio?.duration;
            const total = Number.isFinite(rawDur) && rawDur > 0 ? rawDur : fallbackSec;
            const elapsed = previewAudio ? (previewAudio.currentTime || 0) : 0;
            const pct = total > 0 ? Math.max(0, Math.min(100, (elapsed / total) * 100)) : 0;
            if (previewProgressFill) previewProgressFill.style.width = `${pct}%`;
            if (previewSeek) {
                previewSeek.value = String(Math.round(pct * 10));
                previewSeek.setAttribute('aria-valuetext', `${formatTime(elapsed)} / ${formatTime(total)}`);
            }
            if (previewTimer) previewTimer.textContent = `${formatTime(elapsed)} / ${formatTime(total)}`;
            if (previewPlay) {
                const isPlaying = Boolean(previewAudio && !previewAudio.paused);
                setIconHtml(previewPlay, isPlaying ? 'fas fa-pause' : 'fas fa-play');
                previewPlay.setAttribute('aria-pressed', String(isPlaying));
                previewPlay.setAttribute('aria-label', isPlaying ? 'Pause voice preview' : 'Play voice preview');
            }
        }

        function probeAudioElement(blob, fallbackElapsedMs) {
            return new Promise(resolve => {
                let url = '';
                try {
                    url = URL.createObjectURL(blob);
                } catch (_) {
                    resolve({ ok: false, reason: 'Could not read recorded audio.' });
                    return;
                }
                const audio = new Audio();
                audio.preload = 'metadata';
                let finished = false;
                let infinitySeeked = false;
                let infinityTimer = null;

                const cleanup = result => {
                    if (finished) return;
                    finished = true;
                    clearTimeout(probeTimer);
                    if (infinityTimer) clearTimeout(infinityTimer);
                    audio.onloadedmetadata = null;
                    audio.oncanplay = null;
                    audio.ondurationchange = null;
                    audio.onerror = null;
                    try { audio.pause(); audio.removeAttribute('src'); audio.load(); } catch (_) {}
                    try { URL.revokeObjectURL(url); } catch (_) {}
                    resolve(result);
                };

                const probeTimer = setTimeout(() => {
                    cleanup({ ok: false, reason: 'Recorded audio could not be verified for playback.' });
                }, 1200);

                const finalizeReady = () => {
                    if (audio.error) {
                        cleanup({ ok: false, reason: 'Recorded audio is incomplete or unreadable.' });
                        return;
                    }
                    const dur = audio.duration;
                    if (dur === Infinity && !infinitySeeked) {
                        infinitySeeked = true;
                        try { audio.currentTime = 1e101; } catch (_) {}
                        infinityTimer = setTimeout(() => {
                            if (audio.error || audio.readyState < 1) {
                                cleanup({ ok: false, reason: 'Recorded audio is incomplete or unreadable.' });
                            } else if (Number.isFinite(audio.duration) && audio.duration <= 0.05) {
                                cleanup({ ok: false, reason: 'Voice recording contains no playable audio.' });
                            } else {
                                const resolvedMs = Number.isFinite(audio.duration) && audio.duration > 0
                                    ? Math.round(audio.duration * 1000)
                                    : fallbackElapsedMs;
                                cleanup({ ok: true, durationMs: resolvedMs });
                            }
                        }, 250);
                        return;
                    }
                    if (Number.isFinite(dur) && dur <= 0.05) {
                        cleanup({ ok: false, reason: 'Voice recording contains no playable audio.' });
                        return;
                    }
                    const verifiedMs = Number.isFinite(dur) && dur > 0 ? Math.round(dur * 1000) : fallbackElapsedMs;
                    cleanup({ ok: true, durationMs: verifiedMs });
                };

                audio.onerror = () => cleanup({ ok: false, reason: 'Recorded audio is incomplete or corrupted.' });
                audio.onloadedmetadata = () => {
                    if (audio.duration === Infinity && !infinitySeeked) {
                        finalizeReady();
                        return;
                    }
                    if (audio.readyState >= 1) finalizeReady();
                };
                audio.ondurationchange = () => {
                    if (Number.isFinite(audio.duration) && audio.duration > 0) finalizeReady();
                };
                audio.oncanplay = () => {
                    if (audio.duration !== Infinity || infinitySeeked) finalizeReady();
                };

                audio.src = url;
                try { audio.load(); } catch (_) {}
            });
        }

        async function validateRecordedAudio(blob, mimeType, fallbackElapsedMs) {
            if (!blob || blob.size < 200) {
                return { ok: false, reason: 'Voice recording was empty or too short.' };
            }
            if (blob.size > MAX_VOICE_BYTES) {
                return { ok: false, reason: 'Voice notes must be at most 5 MB.' };
            }
            const rawMime = (mimeType || blob.type || '').trim();
            const baseMime = rawMime.split(';')[0].trim().toLowerCase();
            if (rawMime) {
                if (!baseMime.startsWith('audio/') && baseMime !== 'video/webm') {
                    return { ok: false, reason: 'Recorded audio format is unsupported or invalid.' };
                }
                try {
                    const testAudio = document.createElement('audio');
                    if (typeof testAudio.canPlayType === 'function') {
                        const canFull = testAudio.canPlayType(rawMime);
                        const canBase = baseMime ? testAudio.canPlayType(baseMime) : '';
                        if (!canFull && !canBase) {
                            return { ok: false, reason: 'Recorded audio format is not supported for playback.' };
                        }
                    }
                } catch (_) {}
            }
            return probeAudioElement(blob, fallbackElapsedMs);
        }

        function enterPreviewState(blob, mimeType, durationMs, optionsPreview = {}) {
            releasePreviewResources();
            const objectUrl = URL.createObjectURL(blob);
            previewData = { blob, mimeType, durationMs, objectUrl };
            const audio = new Audio(objectUrl);
            previewAudio = audio;

            audio.addEventListener('loadedmetadata', syncPreviewPlaybackUI);
            audio.addEventListener('durationchange', syncPreviewPlaybackUI);
            audio.addEventListener('timeupdate', syncPreviewPlaybackUI);
            audio.addEventListener('play', () => {
                stopFeedPlayback();
                syncPreviewPlaybackUI();
            });
            audio.addEventListener('pause', syncPreviewPlaybackUI);
            audio.addEventListener('ended', () => {
                try { audio.currentTime = 0; } catch (_) {}
                syncPreviewPlaybackUI();
            });
            audio.addEventListener('error', () => {
                if (recordingState === 'preview') {
                    setComposerStatus('Unable to play this voice recording.', true);
                }
            });

            recordingState = 'preview';
            isPreviewArming = true;
            previewArmTimer = setTimeout(() => {
                previewArmTimer = null;
                isPreviewArming = false;
                if (!isDestroyed && recordingState === 'preview') {
                    syncComposerUI();
                }
            }, 320);
            setComposerStatus('');
            syncComposerUI();
            syncPreviewPlaybackUI();
            if (optionsPreview.focusPlay && previewPlay) {
                try { previewPlay.focus({ preventScroll: true }); } catch (_) {}
            }
        }

        async function startVoiceRecording() {
            if (recordingState !== 'idle') return;
            if (isDestroyed) return;
            if (!isAllowed('design.chat_send_voice', true)) return;
            if (!voiceComposerCompatible) {
                setComposerStatus('Chat interface needs a refresh before recording.', true);
                syncComposerUI();
                return;
            }
            if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== 'function' || !window.MediaRecorder) {
                setComposerStatus('Audio recording is not supported in this browser.', true);
                return;
            }

            recordingState = 'requesting';
            recordingAborted = false;
            recorderStopFailure = false;
            setComposerStatus('Requesting microphone access…', false);
            syncComposerUI();

            try {
                const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 }, video: false });
                if (recordingAborted || isDestroyed || recordingState !== 'requesting' || scope?.signal?.aborted || !root.isConnected) {
                    try { stream.getTracks().forEach(t => { try { t.stop(); } catch (_) {} }); } catch (_) {}
                    if (recordingState === 'requesting') resetVoiceToIdle(true);
                    return;
                }

                stopFeedPlayback();
                mediaStream = stream;
                audioChunks = [];
                const onTrackEnded = () => {
                    if (recordingAborted || isDestroyed) return;
                    if (recordingState === 'recording' || recordingState === 'requesting') {
                        resetVoiceToIdle(false);
                        setComposerStatus('Microphone input ended unexpectedly. Please check your device and try again.', true);
                    }
                };
                try {
                    stream.getTracks().forEach(track => {
                        if (typeof track.addEventListener === 'function') {
                            track.addEventListener('ended', onTrackEnded);
                            trackCleanupFns.push(() => {
                                try { track.removeEventListener('ended', onTrackEnded); } catch (_) {}
                            });
                        }
                    });
                } catch (_) {}

                const selectedMime = detectSupportedMimeType();
                try {
                    mediaRecorder = selectedMime ? new MediaRecorder(stream, { mimeType: selectedMime }) : new MediaRecorder(stream);
                } catch (_) {
                    mediaRecorder = new MediaRecorder(stream);
                }
                const activeRecorder = mediaRecorder;

                activeRecorder.ondataavailable = e => {
                    if (e.data && e.data.size > 0) audioChunks.push(e.data);
                };

                activeRecorder.onerror = () => {
                    recorderStopFailure = true;
                    if (isDestroyed) return;
                    resetVoiceToIdle(false);
                    setComposerStatus('A recording error occurred. Please try again.', true);
                };

                if (typeof activeRecorder.addEventListener === 'function') {
                    activeRecorder.addEventListener('stop', () => {
                        if (activeRecorder !== mediaRecorder || recordingAborted || isDestroyed) return;
                        if (recordingState === 'recording') {
                            resetVoiceToIdle(false);
                            setComposerStatus('Recording stopped unexpectedly. Please try again.', true);
                        }
                    });
                }

                activeRecorder.start(250);
                recordingState = 'recording';
                recordSeconds = 0;
                recordStartedAt = Date.now();
                setComposerStatus('');
                if (recordingTimer) recordingTimer.textContent = '0:00';
                syncComposerUI();

                recordInterval = setInterval(() => {
                    recordSeconds++;
                    if (recordingTimer) recordingTimer.textContent = formatTime(recordSeconds);
                    if (recordSeconds >= MAX_VOICE_SECONDS) {
                        stopRecordingToPreview();
                    }
                }, 1000);
            } catch (err) {
                if (isDestroyed) return;
                resetVoiceToIdle(false);
                const isDenied = err && (err.name === 'NotAllowedError' || err.name === 'PermissionDeniedError');
                setComposerStatus(isDenied ? 'Microphone permission was denied.' : 'Microphone access is unavailable.', true);
            }
        }

        function cancelVoiceRecording() {
            resetVoiceToIdle(true);
        }

        async function stopRecordingToPreview() {
            if (recordingState !== 'recording') return;
            const activeFocus = root.activeElement || document.activeElement;
            const hadStopFocus = Boolean(recordingStop && activeFocus === recordingStop);
            recordingState = 'stopping';
            syncComposerUI();

            if (recordInterval) {
                clearInterval(recordInterval);
                recordInterval = null;
            }

            const elapsedMs = Math.max(recordSeconds * 1000, Date.now() - recordStartedAt, 1000);
            const recorderRef = mediaRecorder;
            const mimeFromRecorder = recorderRef?.mimeType || '';

            if (!recorderRef || recorderRef.state === 'inactive' || recorderStopFailure) {
                audioChunks = [];
                releaseMicrophone();
                resetVoiceToIdle(false);
                setComposerStatus('Recording stopped unexpectedly before finalizing. Please try again.', true);
                return;
            }

            let stopTimedOut = false;
            try {
                if (audioChunks.length === 0 && recorderRef.state === 'recording' && typeof recorderRef.requestData === 'function') {
                    try { recorderRef.requestData(); } catch (_) {}
                }
                await new Promise(resolve => {
                    let settled = false;
                    const finishResolve = () => {
                        if (settled) return;
                        settled = true;
                        clearTimeout(timeout);
                        stopMediaTracksOnly();
                        setTimeout(resolve, audioChunks.length === 0 ? 80 : 40);
                    };
                    const timeout = setTimeout(() => {
                        stopTimedOut = true;
                        finishResolve();
                    }, RECORDER_STOP_TIMEOUT_MS);
                    recorderRef.addEventListener('stop', finishResolve, { once: true });
                    try {
                        recorderRef.stop();
                    } catch (_) {
                        finishResolve();
                    }
                });
            } finally {
                mediaRecorder = null;
                releaseMicrophone();
            }

            if (recordingAborted || isDestroyed || scope?.signal?.aborted || !root.isConnected || recorderStopFailure) {
                audioChunks = [];
                if (recordingState !== 'idle') resetVoiceToIdle(true);
                return;
            }

            if (stopTimedOut && audioChunks.length === 0) {
                audioChunks = [];
                resetVoiceToIdle(false);
                setComposerStatus('Recording did not finalize cleanly. Please try again.', true);
                return;
            }

            const effectiveMime = mimeFromRecorder || (audioChunks[0] && audioChunks[0].type) || detectSupportedMimeType() || 'audio/webm';
            const blob = new Blob(audioChunks, { type: effectiveMime });
            audioChunks = [];

            const validation = await validateRecordedAudio(blob, effectiveMime, elapsedMs);
            if (recordingAborted || isDestroyed || scope?.signal?.aborted || !root.isConnected) {
                if (recordingState !== 'idle') resetVoiceToIdle(true);
                return;
            }

            if (!validation.ok) {
                resetVoiceToIdle(false);
                setComposerStatus(stopTimedOut ? 'Recording could not be finalized cleanly. Please try again.' : validation.reason, true);
                return;
            }

            enterPreviewState(blob, effectiveMime, validation.durationMs || elapsedMs, { focusPlay: hadStopFocus });
        }

        function discardPreviewVoice() {
            if (recordingState !== 'preview') return;
            resetVoiceToIdle(true);
        }

        function togglePreviewPlayback() {
            if (recordingState !== 'preview' || !previewAudio) return;
            if (previewAudio.paused) {
                previewAudio.play().catch(() => {
                    syncPreviewPlaybackUI();
                });
            } else {
                previewAudio.pause();
            }
        }

        async function sendPreviewVoice() {
            if (recordingState !== 'preview' || isPreviewArming || !previewData?.blob || isDestroyed) return;
            if (!isAllowed('design.chat_send_voice', true)) return;

            if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                // Network failure detected before submission: confirmed not sent
                setComposerStatus('No internet connection — voice message was not sent. Check your connection and retry.', true);
                return;
            }

            if (previewAudio && !previewAudio.paused) {
                try { previewAudio.pause(); } catch (_) {}
            }

            recordingState = 'sending';
            setComposerStatus('Sending voice message…', false);
            syncComposerUI();

            const uploadController = new AbortController();
            activeUploadController = uploadController;
            let didTimeout = false;
            const timeoutMs = Number(window.FABRO_VOICE_UPLOAD_TIMEOUT_MS) > 0
                ? Number(window.FABRO_VOICE_UPLOAD_TIMEOUT_MS)
                : VOICE_UPLOAD_TIMEOUT_MS;
            const uploadTimer = setTimeout(() => {
                didTimeout = true;
                try { uploadController.abort(); } catch (_) {}
            }, timeoutMs);

            try {
                const filename = filenameForMimeType(previewData.mimeType);
                const formData = new FormData();
                formData.append('voice_note', previewData.blob, filename);
                formData.append('csrfmiddlewaretoken', getCsrfToken());

                const res = await fetch(`/api/patterns/${patternId}/chat/send-voice/`, {
                    method: 'POST',
                    body: formData,
                    credentials: 'same-origin',
                    signal: uploadController.signal,
                });
                const data = await res.json().catch(() => null);
                if (isDestroyed) return;

                if (res.ok && data && (data.success || data.status === 'success') && data.message) {
                    resetVoiceToIdle(true);
                    upsertLocalMessage(data.message, true);
                    return;
                }

                const gatewayAmbiguous = res.status === 408 || res.status === 502 || res.status === 503 || res.status === 504;
                const hasStructuredRejection = Boolean(
                    data && (data.status === 'error' || data.success === false || typeof data.message === 'string' || typeof data.error === 'string')
                );
                const clientRejection = res.status >= 400 && res.status < 500 && res.status !== 408;

                if (!gatewayAmbiguous && (clientRejection || hasStructuredRejection)) {
                    // Confirmed server rejection: safe to retain preview for retry or discard
                    recordingState = 'preview';
                    syncComposerUI();
                    const detail = (data && (data.message || data.error)) || `HTTP ${res.status}`;
                    setComposerStatus(`Upload rejected: ${detail} You can retry or discard.`, true);
                    return;
                }

                // Uncertain outcome (e.g. 502/504 gateway error or truncated non-JSON response after commit)
                recordingState = 'preview';
                syncComposerUI();
                setComposerStatus(
                    'Upload response was interrupted — this voice message may already have been sent. Check the conversation before retrying or discarding.',
                    true
                );
                loadMessages(false);
            } catch (_) {
                if (isDestroyed) return;
                // Uncertain outcome (network failure or timeout after submission started): never auto-retry
                recordingState = 'preview';
                syncComposerUI();
                const msg = didTimeout
                    ? 'Upload timed out — this voice message may already have been sent. Check the conversation before retrying or discarding.'
                    : 'Upload connection interrupted — this voice message may already have been sent. Check the conversation before retrying or discarding.';
                setComposerStatus(msg, true);
                loadMessages(false);
            } finally {
                clearTimeout(uploadTimer);
                if (activeUploadController === uploadController) {
                    activeUploadController = null;
                }
            }
        }

        // Feed Voice Audio Playback controller
        function playVoice(voiceDiv) {
            const voiceUrl = voiceDiv.dataset.voiceUrl;
            const playBtn = voiceDiv.querySelector('.voice-play-btn');
            const fill = voiceDiv.querySelector('.voice-progress-fill');
            const dur = voiceDiv.querySelector('.voice-duration');

            if (activeAudio && activeVoiceBubble === voiceDiv) {
                if (!activeAudio.paused) {
                    activeAudio.pause();
                    if (playBtn) {
                        setIconHtml(playBtn, 'fas fa-play');
                        playBtn.setAttribute('aria-pressed', 'false');
                        playBtn.setAttribute('aria-label', 'Play voice message');
                    }
                } else {
                    activeAudio.play().catch(() => {});
                    if (playBtn) {
                        setIconHtml(playBtn, 'fas fa-pause');
                        playBtn.setAttribute('aria-pressed', 'true');
                        playBtn.setAttribute('aria-label', 'Pause voice message');
                    }
                }
                return;
            }

            stopFeedPlayback();
            if (previewAudio && !previewAudio.paused) {
                try { previewAudio.pause(); } catch (_) {}
            }

            activeVoiceBubble = voiceDiv;
            const audio = new Audio(voiceUrl);
            activeAudio = audio;

            audio.addEventListener('timeupdate', () => {
                if (activeAudio !== audio || !audio.duration) return;
                const pct = (audio.currentTime / audio.duration) * 100;
                if (fill) fill.style.width = `${pct}%`;
                if (dur) setTextInPlace(dur, `${formatTime(audio.currentTime)} / ${formatTime(audio.duration)}`);
            });

            audio.addEventListener('ended', () => {
                if (activeAudio !== audio) return;
                if (playBtn) {
                    setIconHtml(playBtn, 'fas fa-play');
                    playBtn.setAttribute('aria-pressed', 'false');
                    playBtn.setAttribute('aria-label', 'Play voice message');
                }
                if (fill) fill.style.width = '0%';
                if (dur) setTextInPlace(dur, formatTime(audio.duration));
                activeAudio = null;
                activeVoiceBubble = null;
            });

            audio.addEventListener('play', () => {
                if (activeAudio !== audio || !playBtn) return;
                setIconHtml(playBtn, 'fas fa-pause');
                playBtn.setAttribute('aria-pressed', 'true');
                playBtn.setAttribute('aria-label', 'Pause voice message');
            });

            audio.play().catch(() => {
                if (playBtn) {
                    setIconHtml(playBtn, 'fas fa-play');
                    playBtn.setAttribute('aria-pressed', 'false');
                }
            });
        }

        // Edit text message handler
        async function editMessage(_bubble, msgId) {
            const currentMsg = messagesList.find(m => m.id === msgId);
            if (!currentMsg) return;
            const newText = prompt('Edit your message:', currentMsg.text);
            if (newText === null || newText.trim() === '' || newText === currentMsg.text) return;

            try {
                const body = new FormData();
                body.set('message', newText.trim());
                body.set('csrfmiddlewaretoken', getCsrfToken());

                const res = await fetch(`/api/patterns/chat/${msgId}/edit/`, {
                    method: 'POST',
                    body,
                    credentials: 'same-origin',
                });
                const data = await res.json().catch(() => ({}));
                if (isDestroyed) return;
                if (res.ok && (data.success || data.status === 'success') && data.message) {
                    upsertLocalMessage(data.message, false);
                } else {
                    setComposerStatus(data.message || data.error || 'Could not edit message.', true);
                }
            } catch (_) {
                if (!isDestroyed) setComposerStatus('Network error while editing message.', true);
            }
        }

        // Delete message handler
        async function deleteMessage(_bubble, msgId) {
            if (!confirm('Are you sure you want to delete this message?')) return;

            try {
                const body = new FormData();
                body.set('csrfmiddlewaretoken', getCsrfToken());

                const res = await fetch(`/api/patterns/chat/${msgId}/delete/`, {
                    method: 'POST',
                    body,
                    credentials: 'same-origin',
                });
                const data = await res.json().catch(() => ({}));
                if (isDestroyed) return;
                if (res.ok && (data.success || data.status === 'success') && data.message) {
                    upsertLocalMessage(data.message, false);
                } else {
                    setComposerStatus(data.message || data.error || 'Could not delete message.', true);
                }
            } catch (_) {
                if (!isDestroyed) setComposerStatus('Network error while deleting message.', true);
            }
        }

        // Event Listeners Setup
        if (textarea) {
            scope.listen(textarea, 'input', () => {
                adjustTextareaHeight();
                updateActionButton();
            });

            scope.listen(textarea, 'keydown', e => {
                if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    sendTextMessage();
                }
            });
        }

        if (actionBtn) {
            scope.listen(actionBtn, 'click', () => {
                if (actionBtn.dataset.mode === 'send') {
                    sendTextMessage();
                } else {
                    startVoiceRecording();
                }
            });
        }

        const composerRegion = root.querySelector('#patternChatBottomRegion') || root;
        scope.listen(composerRegion, 'click', e => {
            const target = e.target instanceof Element ? e.target : e.target?.parentElement;
            if (!target) return;

            const cancelBtn = target.closest('#chatRecordingCancel, .recording-cancel-btn');
            if (cancelBtn && composerRegion.contains(cancelBtn)) {
                e.preventDefault();
                cancelVoiceRecording();
                return;
            }

            const stopBtn = target.closest('#chatRecordingStop, #chatRecordingSend, .recording-stop-btn');
            if (stopBtn && composerRegion.contains(stopBtn)) {
                e.preventDefault();
                stopRecordingToPreview();
                return;
            }

            const playBtn = target.closest('#chatPreviewPlay, .preview-play-btn');
            if (playBtn && composerRegion.contains(playBtn)) {
                e.preventDefault();
                togglePreviewPlayback();
                return;
            }

            const discardBtn = target.closest('#chatPreviewDiscard, .preview-discard-btn');
            if (discardBtn && composerRegion.contains(discardBtn)) {
                e.preventDefault();
                discardPreviewVoice();
                return;
            }

            const sendBtn = target.closest('#chatPreviewSend, .preview-send-btn');
            if (sendBtn && composerRegion.contains(sendBtn)) {
                e.preventDefault();
                sendPreviewVoice();
            }
        });

        if (previewSeek) {
            scope.listen(previewSeek, 'input', () => {
                if (recordingState !== 'preview' || !previewAudio || !previewData) return;
                const fallbackSec = previewData.durationMs ? previewData.durationMs / 1000 : 0;
                const total = Number.isFinite(previewAudio.duration) && previewAudio.duration > 0 ? previewAudio.duration : fallbackSec;
                if (total > 0) {
                    const pct = Math.max(0, Math.min(1, Number(previewSeek.value) / 1000));
                    try { previewAudio.currentTime = pct * total; } catch (_) {}
                    syncPreviewPlaybackUI();
                }
            });
        }

        if (emojiBtn && emojiPopover) {
            scope.listen(emojiBtn, 'click', e => {
                e.stopPropagation();
                emojiPopover.hidden = !emojiPopover.hidden;
            });

            scope.listen(emojiPopover, 'click', e => {
                const btn = e.target.closest('.emoji-btn');
                if (!btn || !textarea) return;
                const emoji = btn.textContent;
                const start = textarea.selectionStart || 0;
                const end = textarea.selectionEnd || 0;
                const val = textarea.value;
                textarea.value = val.substring(0, start) + emoji + val.substring(end);
                textarea.selectionStart = textarea.selectionEnd = start + emoji.length;
                textarea.focus();
                adjustTextareaHeight();
                updateActionButton();
                emojiPopover.hidden = true;
            });

            scope.listen(root, 'click', e => {
                if (!emojiPopover.hidden && !emojiPopover.contains(e.target) && e.target !== emojiBtn) {
                    emojiPopover.hidden = true;
                }
            });
        }

        // Message delegation for voice playback, edit, and delete
        scope.listen(messagesContainer, 'click', e => {
            const track = e.target.closest('.voice-waveform-track');
            if (track && activeAudio && activeVoiceBubble) {
                const rect = track.getBoundingClientRect();
                const clickX = e.clientX - rect.left;
                const pct = Math.max(0, Math.min(1, clickX / rect.width));
                if (activeAudio.duration) {
                    activeAudio.currentTime = pct * activeAudio.duration;
                }
                return;
            }

            const playBtn = e.target.closest('.voice-play-btn');
            if (playBtn) {
                const voiceDiv = playBtn.closest('.bubble-voice');
                if (voiceDiv) playVoice(voiceDiv);
                return;
            }

            const editBtn = e.target.closest('.btn-edit');
            if (editBtn) {
                const bubble = editBtn.closest('.chat-bubble');
                const msgId = Number(bubble?.dataset.messageId);
                if (msgId) editMessage(bubble, msgId);
                return;
            }

            const delBtn = e.target.closest('.btn-delete');
            if (delBtn) {
                const bubble = delBtn.closest('.chat-bubble');
                const msgId = Number(bubble?.dataset.messageId);
                if (msgId) deleteMessage(bubble, msgId);
            }
        });

        function destroy() {
            if (isDestroyed) return;
            isDestroyed = true;
            stopPollingTimer();
            if (activeUploadController) {
                try { activeUploadController.abort(); } catch (_) {}
                activeUploadController = null;
            }
            resetVoiceToIdle(true);
            stopFeedPlayback();
            if (root.__fabroPatternChatController === controller) {
                root.__fabroPatternChatController = null;
            }
        }

        // Initial Permissions & Load
        applyPermissions();
        if (scope?.listen) {
            scope.listen(document, 'fabro:access-changed', () => {
                applyPermissions();
            });
            scope.listen(document, 'visibilitychange', () => {
                if (!document.hidden && !isDestroyed && isAllowed('design.chat_view', true)) {
                    loadMessages(false);
                }
            });
            scope.listen(window, 'online', () => {
                if (!document.hidden && !isDestroyed && isAllowed('design.chat_view', true)) {
                    loadMessages(false);
                }
            });
        }
        loadMessages(true);
        startPollingTimer();

        if (scope?.signal) {
            scope.signal.addEventListener('abort', destroy, { once: true });
        }

        const controller = {
            contractVersion: CHAT_CONTRACT_VERSION,
            isVoiceCompatible: () => voiceComposerCompatible,
            reload: () => loadMessages(false),
            updateAccess: () => applyPermissions(),
            hasDraft: () => Boolean(textarea?.value.trim()) || recordingState !== 'idle',
            getVoiceState: () => recordingState,
            destroy: () => destroy(),
        };
        root.__fabroPatternChatController = controller;
        return controller;
    }

    initPatternChat.CONTRACT_VERSION = 'bug015-voice-preview-v2';
    window.fabroInitPatternChat = initPatternChat;
})();
