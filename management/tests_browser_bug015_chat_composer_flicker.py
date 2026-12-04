"""Playwright Chrome E2E tests for BUG-015 Pattern Chat composer states and flicker elimination."""
import base64
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
import wave

from django.contrib.auth.models import User
from django.contrib.staticfiles import storage as django_static_storage
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import Client, override_settings
from django.urls import reverse
from PIL import Image
from playwright.sync_api import expect, sync_playwright

from management import tests_browser_swatch_photos as browser_support
from management.models import (
    ApprovalRoles,
    Brand,
    DesignApprovalResetAudit,
    MasterSetting,
    Model,
    PatternChatMessage,
    PatternDesignFolder,
    PatternDesignImage,
    SubModel,
    WorkflowRoles,
    YearRange,
)
from management.services.design_approvals import (
    record_design_review_decision,
    submit_design_for_approval,
)
from management.services.pattern_chat import (
    delete_pattern_message,
    edit_pattern_text,
    send_pattern_text,
    send_pattern_voice,
)

ARTIFACT_DIR = Path(r'C:\Users\POWER-13\.gemini\antigravity\brain\4d12d8df-c492-422c-a2d8-c47da1435c7c')
_DEFAULT_WINDOWS_BRAVE = Path(r'C:\Users\POWER-13\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe')


def _resolve_brave_executable():
    candidates = []
    env_path = os.getenv('BRAVE_EXECUTABLE', '').strip()
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(_DEFAULT_WINDOWS_BRAVE)
    for binary in ('brave-browser', 'brave'):
        found = shutil.which(binary)
        if found:
            candidates.append(Path(found))
    candidates.extend([
        Path('/usr/bin/brave-browser'),
        Path('/usr/bin/brave'),
        Path('/opt/brave.com/brave/brave-browser'),
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return _DEFAULT_WINDOWS_BRAVE


BRAVE_EXECUTABLE = _resolve_brave_executable()


def _launch_browser(playwright, kind='chrome', extra_args=None):
    launch_opts = {'headless': True}
    if extra_args:
        launch_opts['args'] = list(extra_args)
    if kind == 'brave':
        brave_path = _resolve_brave_executable()
        if not brave_path.is_file():
            return None
        launch_opts['executable_path'] = str(brave_path)
        return playwright.chromium.launch(**launch_opts)
    try:
        return playwright.chromium.launch(channel='chrome', **launch_opts)
    except Exception:
        return playwright.chromium.launch(**launch_opts)


def _launch_chrome(playwright, extra_args=None):
    return _launch_browser(playwright, kind='chrome', extra_args=extra_args)


def _press(locator, is_mobile=False):
    if is_mobile:
        locator.tap()
    else:
        locator.click()


def _png_bytes(color='teal'):
    buf = io.BytesIO()
    Image.new('RGB', (240, 160), color).save(buf, format='PNG')
    return buf.getvalue()


def _wav_bytes(duration_sec=1.2):
    buf = io.BytesIO()
    frames = int(16000 * duration_sec)
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b'\x05\x00' * frames)
    return buf.getvalue()


def _wait_for_shared_chat_root(page):
    page.wait_for_function("""() => {
        const host = document.querySelector('[data-comparison-pattern-chat]');
        const sr = host && host.shadowRoot;
        return Boolean(sr && sr.querySelector('#patternChatMessages') && sr.querySelector('#chatInputRow'));
    }""")


def _install_controlled_recorder_mock(
    page,
    *,
    deny=False,
    slow_ms=0,
    wav_b64='',
    stop_delay_ms=0,
    delayed_data_ms=0,
    never_stop=False,
    pre_inactive=False,
    empty_audio=False,
    corrupted_audio=False,
    zero_duration_wav=False,
    mime_type='audio/wav',
):
    page.evaluate(
        """({
            deny, slowMs, wavB64, stopDelayMs, delayedDataMs,
            neverStop, preInactive, emptyAudio, corruptedAudio,
            zeroDurationWav, mimeType
        }) => {
            window.__bug015Mock = {
                getUserMediaCalls: 0,
                trackStopCalls: 0,
                revokeCalls: 0,
                stopCalls: 0,
                pendingResolves: [],
                lastRecorder: null,
                lastTrack: null,
                triggerTrackEnded: () => {
                    const tr = window.__bug015Mock.lastTrack;
                    if (!tr) return;
                    (tr._endedListeners || []).slice().forEach(fn => fn());
                },
                triggerUnexpectedStop: () => {
                    const rec = window.__bug015Mock.lastRecorder;
                    if (!rec) return;
                    rec.state = 'inactive';
                    (rec._stopListeners || []).slice().forEach(fn => fn());
                },
            };
            const origRevoke = URL.revokeObjectURL.bind(URL);
            URL.revokeObjectURL = (url) => {
                window.__bug015Mock.revokeCalls++;
                return origRevoke(url);
            };
            const fakeStream = () => {
                const track = {
                    _endedListeners: [],
                    addEventListener: (ev, fn) => {
                        if (ev === 'ended') track._endedListeners.push(fn);
                    },
                    removeEventListener: (ev, fn) => {
                        if (ev === 'ended') {
                            track._endedListeners = track._endedListeners.filter(f => f !== fn);
                        }
                    },
                    stop: () => { window.__bug015Mock.trackStopCalls++; },
                };
                window.__bug015Mock.lastTrack = track;
                return { getTracks: () => [track] };
            };
            Object.defineProperty(navigator, 'mediaDevices', {
                configurable: true,
                value: {
                    getUserMedia: () => {
                        window.__bug015Mock.getUserMediaCalls++;
                        if (deny) {
                            const err = new Error('Permission denied by user');
                            err.name = 'NotAllowedError';
                            return Promise.reject(err);
                        }
                        if (slowMs > 0) {
                            return new Promise(resolve => {
                                const timer = setTimeout(() => resolve(fakeStream()), slowMs);
                                window.__bug015Mock.pendingResolves.push(() => {
                                    clearTimeout(timer);
                                    resolve(fakeStream());
                                });
                            });
                        }
                        return Promise.resolve(fakeStream());
                    },
                },
            });
            let raw;
            if (emptyAudio) {
                raw = new Uint8Array([1, 2, 3, 4]);
            } else if (corruptedAudio) {
                raw = new Uint8Array(512);
                raw.fill(0xff);
            } else if (zeroDurationWav) {
                raw = new Uint8Array(300);
                const dv = new DataView(raw.buffer);
                // Valid RIFF/WAVE PCM header (44B) + 256 zero bytes while data size claims 0 bytes -> 0s duration!
                raw.set([0x52,0x49,0x46,0x46], 0); // RIFF
                dv.setUint32(4, 36, true);
                raw.set([0x57,0x41,0x56,0x45,0x66,0x6d,0x74,0x20], 8); // WAVEfmt
                dv.setUint32(16, 16, true);
                dv.setUint16(20, 1, true);
                dv.setUint16(22, 1, true);
                dv.setUint32(24, 16000, true);
                dv.setUint32(28, 32000, true);
                dv.setUint16(32, 2, true);
                dv.setUint16(34, 16, true);
                raw.set([0x64,0x61,0x74,0x61], 36); // data
                dv.setUint32(40, 0, true);
            } else {
                raw = Uint8Array.from(atob(wavB64), c => c.charCodeAt(0));
            }
            window.MediaRecorder = class {
                constructor(_stream) {
                    this.state = 'inactive';
                    this.mimeType = mimeType;
                    this.ondataavailable = null;
                    this.onerror = null;
                    this._stopListeners = [];
                    window.__bug015Mock.lastRecorder = this;
                }
                static isTypeSupported(t) { return t === mimeType || t === 'audio/wav'; }
                start() {
                    this.state = preInactive ? 'inactive' : 'recording';
                    if (this.ondataavailable && !emptyAudio && delayedDataMs === 0) {
                        this.ondataavailable({ data: new Blob([raw], { type: this.mimeType }) });
                    }
                }
                requestData() {
                    if (this.ondataavailable && emptyAudio) {
                        this.ondataavailable({ data: new Blob([raw], { type: this.mimeType }) });
                    }
                }
                stop() {
                    window.__bug015Mock.stopCalls++;
                    const finish = () => {
                        this.state = 'inactive';
                        if (this.ondataavailable && delayedDataMs > 0) {
                            setTimeout(() => {
                                if (this.ondataavailable) {
                                    this.ondataavailable({ data: new Blob([raw], { type: this.mimeType }) });
                                }
                            }, delayedDataMs);
                        } else if (this.ondataavailable && emptyAudio) {
                            this.ondataavailable({ data: new Blob([raw], { type: this.mimeType }) });
                        }
                        const ls = this._stopListeners.splice(0);
                        ls.forEach(fn => fn());
                    };
                    if (neverStop) {
                        return;
                    }
                    if (stopDelayMs > 0) {
                        setTimeout(finish, stopDelayMs);
                        return;
                    }
                    finish();
                }
                addEventListener(ev, fn) {
                    if (ev === 'stop') this._stopListeners.push(fn);
                }
            };
        }""",
        {
            'deny': deny,
            'slowMs': slow_ms,
            'wavB64': wav_b64,
            'stopDelayMs': stop_delay_ms,
            'delayedDataMs': delayed_data_ms,
            'neverStop': never_stop,
            'preInactive': pre_inactive,
            'emptyAudio': empty_audio,
            'corruptedAudio': corrupted_audio,
            'zeroDurationWav': zero_duration_wav,
            'mimeType': mime_type,
        },
    )


class _Bug015BaseMixin:
    def _fixture_teardown(self):
        if connection.vendor == 'sqlite':
            mig = importlib.import_module('management.migrations.0060_bug014_admin_approval_reset')
            with connection.schema_editor() as schema_editor:
                mig.remove_reset_immutability_triggers(None, schema_editor)
            try:
                super()._fixture_teardown()
            finally:
                with connection.schema_editor() as schema_editor:
                    mig.install_reset_immutability_triggers(None, schema_editor)
        else:
            super()._fixture_teardown()

    def _setup_fixture(self):
        self.media = TemporaryDirectory(prefix='bug015-browser-')
        self.addCleanup(self.media.cleanup)
        cfg = override_settings(
            MEDIA_ROOT=self.media.name,
            USE_S3_STORAGE=False,
            USE_SUPABASE_STORAGE=False,
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        )
        cfg.enable()
        self.addCleanup(cfg.disable)

        self.india, _ = MasterSetting.objects.get_or_create(category='country', name='India')
        self.uae, _ = MasterSetting.objects.get_or_create(category='country', name='UAE')

        self.admin = self._make_user('b15_admin', WorkflowRoles.ADMIN)
        self.cad = self._make_user('b15_cad', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.ptm = self._make_user('b15_ptm', WorkflowRoles.APPROVER, ApprovalRoles.PTM)
        self.ed = self._make_user('b15_ed', WorkflowRoles.APPROVER, ApprovalRoles.ED)
        self.md = self._make_user('b15_md', WorkflowRoles.APPROVER, ApprovalRoles.MD)
        self.pm = self._make_user('b15_pm', WorkflowRoles.APPROVER, ApprovalRoles.PM)
        self.designer = self._make_user('b15_designer', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.other_designer = self._make_user('b15_other_des', WorkflowRoles.FREELANCE_3D_DESIGNER)
        self.country_exec_uae = self._make_user('b15_ce_uae', WorkflowRoles.COUNTRY_EXECUTIVE, country=self.uae)
        self.no_chat_user = self._make_user('b15_nochat', WorkflowRoles.APPROVER, ApprovalRoles.CAD)
        self.no_chat_user.workflow_profile.activity_permissions = {'design.chat_view': 'deny'}
        self.no_chat_user.workflow_profile.save()

        brand = Brand.objects.create(name='TOYOTA')
        model = Model.objects.create(brand=brand, name='RAV4')
        sub = SubModel.objects.create(model=model, name='BR2 N1')
        self.vehicle = YearRange.objects.create(
            sub_model=sub, year_start=2006, year_end=2012,
            serial_number='S0161', layout_code='RAV4-0161',
        )
        self.vehicle_empty = YearRange.objects.create(
            sub_model=sub, year_start=2013, year_end=2018,
            serial_number='S0162', layout_code='RAV4-0162',
        )
        self.folder = PatternDesignFolder.objects.create(vehicle=self.vehicle, name='Main', created_by=self.designer)

        ref = PatternDesignImage(
            vehicle=self.vehicle, folder=self.folder, uploaded_by=self.admin,
            title='RefSheet.png', is_reference=True, approval_status='pending', file_size=64,
        )
        ref.image.save('ref.png', ContentFile(_png_bytes('navy')))

        self.design1 = PatternDesignImage(
            vehicle=self.vehicle, folder=self.folder, uploaded_by=self.designer,
            title='toyota 161 major.jpg', approval_status='pending', file_size=64,
        )
        self.design1.image.save('toyota_161_major.png', ContentFile(_png_bytes('teal')))
        submit_design_for_approval(self.design1, self.designer)

        self.design2 = PatternDesignImage(
            vehicle=self.vehicle, folder=self.folder, uploaded_by=self.designer,
            title='toyota 161 v2.png', approval_status='pending', file_size=64,
        )
        self.design2.image.save('toyota_161_v2.png', ContentFile(_png_bytes('maroon')))
        submit_design_for_approval(self.design2, self.designer)

        self.empty_design = PatternDesignImage(
            vehicle=self.vehicle_empty, uploaded_by=self.designer,
            title='empty_s0162.png', approval_status='pending', file_size=64,
        )
        self.empty_design.image.save('empty_s0162.png', ContentFile(_png_bytes('olive')))
        submit_design_for_approval(self.empty_design, self.designer)

        for i in range(1, 12):
            PatternChatMessage.objects.create(
                pattern=self.vehicle,
                sender=self.cad if i % 2 else self.designer,
                message=f'Message #{i} verifying headrest stitching margin on S0161',
            )
        self.feed_voice_dict = send_pattern_voice(
            self.vehicle, self.cad,
            SimpleUploadedFile('feed_voice.wav', _wav_bytes(2.0), content_type='audio/wav'),
        )
        self.feed_voice = PatternChatMessage.objects.get(pk=self.feed_voice_dict['id'])

    @staticmethod
    def _make_user(username, role, approval_role='', country=None):
        user = User.objects.create_user(username=username, password='pw')
        prof = user.workflow_profile
        prof.role = role
        prof.approval_role = approval_role
        if country:
            prof.country = country
        prof.save()
        return user

    def _new_context(self, user, viewport, *, has_touch=False, device_scale_factor=1, browser=None):
        client = Client()
        client.force_login(user)
        target_browser = browser or self.browser
        ctx = target_browser.new_context(
            viewport=viewport,
            has_touch=has_touch,
            device_scale_factor=device_scale_factor,
        )
        ctx.add_cookies([{'name': 'sessionid', 'value': client.cookies['sessionid'].value, 'url': self.live_server_url}])
        return ctx


class Bug015RealBrowserAudioTests(_Bug015BaseMixin, StaticLiveServerTestCase):
    """Chrome & Brave MediaStream/MediaRecorder tests using headless Chromium fake-media-stream flags (not a physical hardware mic)."""

    server_thread_class = browser_support.SwatchLiveServerThread

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        fake_media_args = ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream']
        cls.browser = _launch_browser(cls.playwright, kind='chrome', extra_args=fake_media_args)
        cls.brave_browser = _launch_browser(cls.playwright, kind='brave', extra_args=fake_media_args)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, 'brave_browser', None):
            cls.brave_browser.close()
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()

    def setUp(self):
        self._setup_fixture()

    def test_real_chrome_mediarecorder_record_stop_preview_play_and_send(self):
        ctx = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page = ctx.new_page()
        send_voice_requests = []
        page.on('request', lambda req: send_voice_requests.append(req.url) if '/chat/send-voice/' in req.url else None)

        page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page.wait_for_load_state('networkidle')
        page.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page)

        initial_count = PatternChatMessage.objects.filter(pattern=self.vehicle).count()

        # State A: Idle
        idle_state = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return {
                inputDisplay: getComputedStyle(sr.querySelector('#chatInputRow')).display,
                recDisplay: getComputedStyle(sr.querySelector('#chatRecordingBar')).display,
                prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
            };
        }""")
        self.assertEqual(idle_state, {'inputDisplay': 'flex', 'recDisplay': 'none', 'prevDisplay': 'none'})

        # Start fake-media Chrome MediaRecorder via genuine pointer click
        page.locator('[data-comparison-pattern-chat] #chatActionBtn').click()
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatRecordingBar')).display === 'flex';
        }""")
        page.wait_for_timeout(1400)

        rec_state = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return {
                inputDisplay: getComputedStyle(sr.querySelector('#chatInputRow')).display,
                recDisplay: getComputedStyle(sr.querySelector('#chatRecordingBar')).display,
                prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                timer: sr.querySelector('#chatRecordingTimer').textContent,
            };
        }""")
        self.assertEqual(rec_state['inputDisplay'], 'none')
        self.assertEqual(rec_state['recDisplay'], 'flex')
        self.assertEqual(rec_state['prevDisplay'], 'none')
        self.assertEqual(len(send_voice_requests), 0)

        # Genuine pointer click near outer corner of Stop button -> must enter Preview without uploading anything
        stop_loc = page.locator('[data-comparison-pattern-chat] #chatRecordingStop')
        stop_box = stop_loc.bounding_box()
        self.assertGreaterEqual(stop_box['width'], 40)
        self.assertGreaterEqual(stop_box['height'], 40)
        page.mouse.click(stop_box['x'] + 2, stop_box['y'] + 2)
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display === 'flex';
        }""")
        self.assertEqual(len(send_voice_requests), 0)
        self.assertEqual(PatternChatMessage.objects.filter(pattern=self.vehicle).count(), initial_count)

        # Play recorded audio in preview via genuine click and verify progress > 0%
        page.locator('[data-comparison-pattern-chat] #chatPreviewPlay').click()
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            const w = parseFloat(sr.querySelector('#chatPreviewProgressFill').style.width || '0');
            return w > 0;
        }""", timeout=5000)

        # Explicit Send via genuine pointer click -> uploads 1 message and restores Idle
        page.locator('[data-comparison-pattern-chat] #chatPreviewSend').click()
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                && getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display === 'none';
        }""")
        self.assertEqual(len(send_voice_requests), 1)
        self.assertEqual(PatternChatMessage.objects.filter(pattern=self.vehicle).count(), initial_count + 1)
        created = PatternChatMessage.objects.filter(pattern=self.vehicle).order_by('-pk').first()
        self.assertTrue(bool(created.voice_file))

        # Audio download endpoint returns playable content
        c = Client()
        c.force_login(self.admin)
        resp = c.get(reverse('pattern_chat_voice_file', args=[created.pk]))
        self.assertEqual(resp.status_code, 200)
        ctx.close()

    def test_real_chrome_and_brave_edge_125pct_keyboard_and_mobile_tap(self):
        browsers = [('chrome', self.browser)]
        if self.brave_browser is not None:
            browsers.append(('brave', self.brave_browser))
        self.assertIsNotNone(self.brave_browser, 'Brave executable is required on this machine for Follow-up A verification.')

        for name, browser_inst in browsers:
            # 1. Desktop 125% DPI: center icon click, top-left (x+2, y+2), bottom-right (x+w-2, y+h-2), keyboard Enter & Space
            ctx = self._new_context(self.admin, {'width': 1280, 'height': 850}, device_scale_factor=1.25, browser=browser_inst)
            page = ctx.new_page()
            console_errors = []
            page.on('console', lambda m: console_errors.append(m.text) if m.type == 'error' else None)
            send_voice_requests = []
            page.on('request', lambda req: send_voice_requests.append(req.url) if '/chat/send-voice/' in req.url else None)

            page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
            page.wait_for_load_state('networkidle')
            page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            page.wait_for_selector('#designComparisonViewer[open]')
            _wait_for_shared_chat_root(page)

            mic_btn = page.locator('[data-comparison-pattern-chat] #chatActionBtn')
            stop_btn = page.locator('[data-comparison-pattern-chat] #chatRecordingStop')
            discard_btn = page.locator('[data-comparison-pattern-chat] #chatPreviewDiscard')

            for click_kind in ('center', 'top_left_edge', 'bottom_right_edge', 'key_enter', 'key_space'):
                mic_btn.click()
                page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
                page.wait_for_timeout(1200)
                box = stop_btn.bounding_box()
                if click_kind == 'center':
                    page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                elif click_kind == 'top_left_edge':
                    page.mouse.click(box['x'] + 2, box['y'] + 2)
                elif click_kind == 'bottom_right_edge':
                    page.mouse.click(box['x'] + box['width'] - 2, box['y'] + box['height'] - 2)
                elif click_kind == 'key_enter':
                    stop_btn.focus()
                    page.keyboard.press('Enter')
                elif click_kind == 'key_space':
                    stop_btn.focus()
                    page.keyboard.press('Space')
                page.wait_for_function(
                    "() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'",
                    timeout=5000,
                )
                self.assertEqual(len(send_voice_requests), 0, f'{name} {click_kind} must not upload on stop')
                discard_btn.click()
                page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'none'")

            self.assertEqual(console_errors, [], f'{name} desktop console errors')
            ctx.close()

            # 2. Mobile touch .tap() across Chrome & Brave
            m_ctx = self._new_context(self.admin, {'width': 390, 'height': 844}, has_touch=True, browser=browser_inst)
            m_page = m_ctx.new_page()
            m_errors = []
            m_page.on('console', lambda m: m_errors.append(m.text) if m.type == 'error' else None)
            m_page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
            m_page.wait_for_load_state('networkidle')
            m_page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            m_page.wait_for_selector('#designComparisonViewer[open]')
            m_page.locator('[data-mobile-side="approval"]').tap()
            _wait_for_shared_chat_root(m_page)
            m_page.locator('[data-comparison-pattern-chat] #chatActionBtn').tap()
            m_page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
            m_page.wait_for_timeout(1200)
            m_page.locator('[data-comparison-pattern-chat] #chatRecordingStop').tap()
            m_page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
            m_page.locator('[data-comparison-pattern-chat] #chatPreviewDiscard').tap()
            self.assertEqual(m_errors, [], f'{name} mobile console errors')
            m_ctx.close()


class Bug015ChatComposerAndFlickerBrowserTests(_Bug015BaseMixin, StaticLiveServerTestCase):
    """Comprehensive browser verification of composer states, controlled recording/preview lifecycle, 30s flicker immunity, live sync, and RBAC."""

    server_thread_class = browser_support.SwatchLiveServerThread

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        cls.browser = _launch_chrome(cls.playwright)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()

    def setUp(self):
        self._setup_fixture()

    def test_composer_visibility_desktop_mobile_narrow_and_reopen(self):
        viewports = [
            ('desktop_1440', {'width': 1440, 'height': 900}, False, 'bug015_fixed_desktop_idle.png'),
            ('desktop_1280', {'width': 1280, 'height': 850}, False, None),
            ('mobile_390', {'width': 390, 'height': 844}, True, 'bug015_fixed_mobile_idle.png'),
            ('mobile_320', {'width': 320, 'height': 640}, True, None),
        ]
        for label, vp, is_mobile, shot_name in viewports:
            ctx = self._new_context(self.admin, vp)
            page = ctx.new_page()
            page.add_init_script("""
                window.__autoMicCalls = 0;
                if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
                    const orig = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
                    navigator.mediaDevices.getUserMedia = (...a) => { window.__autoMicCalls++; return orig(...a); };
                }
            """)
            page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
            page.wait_for_load_state('networkidle')
            page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            page.wait_for_selector('#designComparisonViewer[open]')
            if is_mobile:
                page.locator('[data-mobile-side="approval"]').click()
            _wait_for_shared_chat_root(page)
            page.wait_for_timeout(400)

            res = page.evaluate("""() => {
                const host = document.querySelector('[data-comparison-pattern-chat]');
                const sr = host.shadowRoot;
                const check = sel => {
                    const el = sr.querySelector(sel);
                    const cs = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return {
                        hidden: el.hidden,
                        display: cs.display,
                        height: Math.round(r.height),
                        width: Math.round(r.width),
                        focusableCount: Array.from(el.querySelectorAll('button,input,textarea')).filter(c => c.offsetParent !== null).length,
                    };
                };
                const container = sr.querySelector('.comparison-pattern-chat-container');
                const bareHiddenSelectors = [];
                for (const sheet of Array.from(document.styleSheets || []).concat(Array.from(sr.styleSheets || []))) {
                    if (!sheet.href || !sheet.href.includes('pattern_chat.css')) continue;
                    try {
                        for (const rule of Array.from(sheet.cssRules || [])) {
                            if (rule.selectorText && rule.selectorText.split(',').some(s => s.trim() === '[hidden]')) {
                                bareHiddenSelectors.push(rule.selectorText);
                            }
                        }
                    } catch (_) {}
                }
                const extStyle = document.createElement('style');
                extStyle.textContent = '.bug015-unrelated-flex { display: flex; }';
                const extEl = document.createElement('div');
                extEl.className = 'bug015-unrelated-flex';
                extEl.hidden = true;
                document.body.append(extStyle, extEl);
                const unrelatedHiddenDisplay = getComputedStyle(extEl).display;
                extEl.remove();
                extStyle.remove();
                return {
                    autoMicCalls: window.__autoMicCalls || 0,
                    inputRow: check('#chatInputRow'),
                    recordingBar: check('#chatRecordingBar'),
                    previewBar: check('#chatVoicePreviewBar'),
                    overflowX: container.scrollWidth > container.clientWidth + 1,
                    bareHiddenSelectors,
                    unrelatedHiddenDisplay,
                };
            }""")
            self.assertEqual(res['bareHiddenSelectors'], [], label)
            self.assertEqual(res['unrelatedHiddenDisplay'], 'flex', label)
            self.assertEqual(res['autoMicCalls'], 0, label)
            self.assertEqual(res['inputRow']['display'], 'flex', label)
            self.assertGreater(res['inputRow']['height'], 0, label)
            self.assertTrue(res['recordingBar']['hidden'], label)
            self.assertEqual(res['recordingBar']['display'], 'none', label)
            self.assertEqual(res['recordingBar']['height'], 0, label)
            self.assertEqual(res['recordingBar']['focusableCount'], 0, label)
            self.assertTrue(res['previewBar']['hidden'], label)
            self.assertEqual(res['previewBar']['display'], 'none', label)
            self.assertEqual(res['previewBar']['height'], 0, label)
            self.assertEqual(res['previewBar']['focusableCount'], 0, label)
            self.assertFalse(res['overflowX'], label)

            if shot_name:
                page.screenshot(path=str(ARTIFACT_DIR / shot_name))

            # Close and reopen -> still idle cleanly
            page.evaluate("window.closeDesignComparison(true)")
            page.wait_for_timeout(150)
            page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            page.wait_for_selector('#designComparisonViewer[open]')
            if is_mobile:
                page.locator('[data-mobile-side="approval"]').click()
            _wait_for_shared_chat_root(page)
            reopen_rec_display = page.evaluate("getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display")
            self.assertEqual(reopen_rec_display, 'none', label)
            ctx.close()

    def test_mocked_voice_lifecycle_denial_cancel_preview_failure_and_context_switch(self):
        wav_b64 = base64.b64encode(_wav_bytes(1.2)).decode('ascii')
        sr_host = '[data-comparison-pattern-chat]'

        for vp, is_mobile, prefix in [
            ({'width': 1440, 'height': 900}, False, 'desktop'),
            ({'width': 390, 'height': 844}, True, 'mobile'),
        ]:
            ctx = self._new_context(self.admin, vp, has_touch=is_mobile)
            page = ctx.new_page()
            page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
            page.wait_for_load_state('networkidle')
            page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            page.wait_for_selector('#designComparisonViewer[open]')
            if is_mobile:
                page.locator('[data-mobile-side="approval"]').tap()
            _wait_for_shared_chat_root(page)

            mic_loc = page.locator(f'{sr_host} #chatActionBtn')
            cancel_loc = page.locator(f'{sr_host} #chatRecordingCancel')
            stop_loc = page.locator(f'{sr_host} #chatRecordingStop')
            play_loc = page.locator(f'{sr_host} #chatPreviewPlay')
            discard_loc = page.locator(f'{sr_host} #chatPreviewDiscard')
            send_loc = page.locator(f'{sr_host} #chatPreviewSend')

            # 1. Permission denial preserves draft and restores Idle with inline error
            page.evaluate("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                sr.querySelector('#chatInputText').value = 'Keep my draft text';
                sr.querySelector('#chatInputText').dispatchEvent(new Event('input'));
            }""")
            _install_controlled_recorder_mock(page, deny=True, wav_b64=wav_b64)
            # Clear textarea temporarily to expose mic -> genuine click/tap
            page.evaluate("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                sr.querySelector('#chatInputText').value = '';
                sr.querySelector('#chatInputText').dispatchEvent(new Event('input'));
            }""")
            _press(mic_loc, is_mobile)
            page.wait_for_function("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                return !sr.querySelector('#chatComposerStatus').hidden;
            }""")
            denied = page.evaluate("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                return {
                    status: sr.querySelector('#chatComposerStatus').textContent,
                    isError: sr.querySelector('#chatComposerStatus').classList.contains('is-error'),
                    recDisplay: getComputedStyle(sr.querySelector('#chatRecordingBar')).display,
                    inputDisplay: getComputedStyle(sr.querySelector('#chatInputRow')).display,
                };
            }""")
            self.assertTrue(denied['isError'])
            self.assertEqual(denied['recDisplay'], 'none')
            self.assertEqual(denied['inputDisplay'], 'flex')

            # 2. Verify requesting state UI + slow permission closed before resolving stops late stream cleanly
            _install_controlled_recorder_mock(page, deny=False, slow_ms=2000, wav_b64=wav_b64)
            _press(mic_loc, is_mobile)
            page.wait_for_timeout(80)
            req_snap = page.evaluate("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                return {
                    inputDisplay: getComputedStyle(sr.querySelector('#chatInputRow')).display,
                    recDisplay: getComputedStyle(sr.querySelector('#chatRecordingBar')).display,
                    prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                    actionDisabled: sr.querySelector('#chatActionBtn').disabled,
                    hasSpinner: sr.querySelector('#chatActionBtn i').className.includes('fa-spin'),
                };
            }""")
            self.assertEqual(req_snap['inputDisplay'], 'flex')
            self.assertEqual(req_snap['recDisplay'], 'none')
            self.assertEqual(req_snap['prevDisplay'], 'none')
            self.assertTrue(req_snap['actionDisabled'])
            self.assertTrue(req_snap['hasSpinner'])
            page.evaluate("window.closeDesignComparison(true)")
            page.evaluate("window.__bug015Mock.pendingResolves.forEach(fn => fn())")
            page.wait_for_timeout(150)
            self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)

            # Reopen on design1 for full Record -> Cancel & Record -> Stop -> Preview -> Discard & Retry -> Send
            page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            page.wait_for_selector('#designComparisonViewer[open]')
            if is_mobile:
                page.locator('[data-mobile-side="approval"]').tap()
            _wait_for_shared_chat_root(page)
            _install_controlled_recorder_mock(page, deny=False, wav_b64=wav_b64)

            voice_post_urls = []
            page.on('request', lambda req: voice_post_urls.append(req.url) if '/chat/send-voice/' in req.url else None)

            # Start recording -> verify State C + timer progression + Cancel discards without upload
            _press(mic_loc, is_mobile)
            page.wait_for_timeout(1250)
            rec_snap = page.evaluate("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                return {
                    inputDisplay: getComputedStyle(sr.querySelector('#chatInputRow')).display,
                    recDisplay: getComputedStyle(sr.querySelector('#chatRecordingBar')).display,
                    prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                    timer: sr.querySelector('#chatRecordingTimer').textContent,
                };
            }""")
            self.assertEqual(rec_snap['inputDisplay'], 'none')
            self.assertEqual(rec_snap['recDisplay'], 'flex')
            self.assertEqual(rec_snap['prevDisplay'], 'none')
            self.assertNotEqual(rec_snap['timer'], '0:00')
            page.screenshot(path=str(ARTIFACT_DIR / f'bug015_fixed_{prefix}_recording.png'))

            _press(cancel_loc, is_mobile)
            page.wait_for_timeout(150)
            self.assertEqual(len(voice_post_urls), 0)
            self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)

            # Start recording -> Stop -> State D Preview (mic stopped, 0 uploads) -> Discard (revokes URL, 0 uploads)
            prev_stops = page.evaluate("window.__bug015Mock.trackStopCalls")
            _press(mic_loc, is_mobile)
            page.wait_for_timeout(300)
            _press(stop_loc, is_mobile)
            page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
            self.assertEqual(len(voice_post_urls), 0)
            self.assertGreater(page.evaluate("window.__bug015Mock.trackStopCalls"), prev_stops)
            page.screenshot(path=str(ARTIFACT_DIR / f'bug015_fixed_{prefix}_preview.png'))

            # Verify preview playback & pause advance time cleanly
            _press(play_loc, is_mobile)
            page.wait_for_function("() => parseFloat(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatPreviewProgressFill').style.width || '0') > 0")
            _press(play_loc, is_mobile)
            preview_info = page.evaluate("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                return {
                    timer: sr.querySelector('#chatPreviewTimer').textContent,
                    width: parseFloat(sr.querySelector('#chatPreviewProgressFill').style.width || '0'),
                };
            }""")
            self.assertGreater(preview_info['width'], 0)

            # Discard preview cleanly
            prev_revokes = page.evaluate("window.__bug015Mock.revokeCalls")
            _press(discard_loc, is_mobile)
            page.wait_for_timeout(150)
            self.assertEqual(len(voice_post_urls), 0)
            self.assertGreater(page.evaluate("window.__bug015Mock.revokeCalls"), prev_revokes)
            self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatInputRow')).display"), 'flex')

            # Record -> Stop -> Switch design upload on SAME pattern -> Preview preserved!
            _press(mic_loc, is_mobile)
            page.wait_for_timeout(200)
            _press(stop_loc, is_mobile)
            page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
            page.locator('[data-comparison-carousel="upload"] [data-file-index="1"]').click()
            page.wait_for_timeout(300)
            if is_mobile:
                page.locator('[data-mobile-side="approval"]').tap()
            self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display"), 'flex')

            # Server HTTP 500 JSON failure -> confirmed rejection preserves preview cleanly
            fail_once = {'active': True}
            def handle_voice(route):
                if fail_once['active']:
                    fail_once['active'] = False
                    route.fulfill(status=500, content_type='application/json', body=json.dumps({'status': 'error', 'message': 'Temporary upload failure'}))
                else:
                    route.continue_()

            if prefix == 'desktop':
                # 6a. Network failure BEFORE submission (offline) -> 0 POSTs, preview preserved
                before_offline_posts = len(voice_post_urls)
                page.evaluate("Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => false });")
                _press(send_loc, is_mobile)
                page.wait_for_timeout(150)
                offline_snap = page.evaluate("""() => {
                    const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                    return {
                        prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                        status: sr.querySelector('#chatComposerStatus').textContent,
                    };
                }""")
                self.assertEqual(len(voice_post_urls), before_offline_posts)
                self.assertEqual(offline_snap['prevDisplay'], 'flex')
                self.assertIn('not sent', offline_snap['status'].lower())
                page.evaluate("Object.defineProperty(navigator, 'onLine', { configurable: true, get: () => true });")

                # 6b. Confirmed server rejection + seeking inside preview
                page.evaluate("""() => {
                    const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                    const seek = sr.querySelector('#chatPreviewSeek');
                    seek.value = '500';
                    seek.dispatchEvent(new Event('input', { bubbles: true }));
                }""")

            page.route(f'**/api/patterns/{self.vehicle.pk}/chat/send-voice/**', handle_voice)
            _press(send_loc, is_mobile)
            page.wait_for_function("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                const st = sr.querySelector('#chatComposerStatus');
                return !st.hidden && st.classList.contains('is-error') && !sr.querySelector('#chatPreviewSend').disabled;
            }""")
            self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display"), 'flex')
            page.unroute(f'**/api/patterns/{self.vehicle.pk}/chat/send-voice/**')

            if prefix == 'desktop':
                # 6c. Uncertain outcome: server actually commits voice note, HTTP response aborts before reaching client
                pre_uncertain_posts = len(voice_post_urls)
                pre_uncertain_db = PatternChatMessage.objects.filter(pattern=self.vehicle).count()
                uncertain_hit = {'done': False}
                def commit_then_abort(route):
                    if not uncertain_hit['done']:
                        uncertain_hit['done'] = True
                        route.fetch()
                        route.abort('failed')
                    else:
                        route.continue_()
                page.route(f'**/api/patterns/{self.vehicle.pk}/chat/send-voice/**', commit_then_abort)
                _press(send_loc, is_mobile)
                page.wait_for_function("""() => {
                    const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                    const st = sr.querySelector('#chatComposerStatus');
                    return !st.hidden && st.textContent.toLowerCase().includes('may already have been sent') && !sr.querySelector('#chatPreviewSend').disabled;
                }""")
                page.wait_for_timeout(4200)
                page.unroute(f'**/api/patterns/{self.vehicle.pk}/chat/send-voice/**')
                # Zero automatic retries; server has +1; preview preserved; refreshed conversation shows new voice message
                self.assertEqual(len(voice_post_urls) - pre_uncertain_posts, 1)
                self.assertEqual(PatternChatMessage.objects.filter(pattern=self.vehicle).count(), pre_uncertain_db + 1)
                uncertain_snap = page.evaluate("""() => {
                    const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                    return {
                        prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                        status: sr.querySelector('#chatComposerStatus').textContent,
                        voiceCount: sr.querySelectorAll('.bubble-voice').length,
                    };
                }""")
                self.assertEqual(uncertain_snap['prevDisplay'], 'flex')
                self.assertIn('before retrying', uncertain_snap['status'].lower())
                self.assertGreaterEqual(uncertain_snap['voiceCount'], 2)
                # User sees message in refreshed feed and discards preview without duplicate creation
                _press(discard_loc, is_mobile)
                page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'none'")
                self.assertEqual(PatternChatMessage.objects.filter(pattern=self.vehicle).count(), pre_uncertain_db + 1)

                # Re-enter preview on S0161 -> switch pattern to S0162 -> S0161 preview discarded & never leaks
                _press(mic_loc, is_mobile)
                page.wait_for_timeout(150)
                _press(stop_loc, is_mobile)
                page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
                revokes_before_switch = page.evaluate("window.__bug015Mock.revokeCalls")
                page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle_empty.pk}&subwindow=patterns")
                page.wait_for_load_state('networkidle')
                page.evaluate(f"window.openDesignComparison({self.empty_design.pk})")
                page.wait_for_selector('#designComparisonViewer[open]')
                _wait_for_shared_chat_root(page)
                self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display"), 'none')
                self.assertEqual(PatternChatMessage.objects.filter(pattern=self.vehicle_empty).count(), 0)
                # Return to S0161 and enter preview for double-click dedup & sending state verification
                page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
                page.wait_for_load_state('networkidle')
                page.evaluate(f"window.openDesignComparison({self.design1.pk})")
                page.wait_for_selector('#designComparisonViewer[open]')
                _wait_for_shared_chat_root(page)
                _install_controlled_recorder_mock(page, wav_b64=wav_b64)
                _press(mic_loc, is_mobile)
                page.wait_for_timeout(150)
                _press(stop_loc, is_mobile)
                page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")

            # Intercept delayed success to capture State E Sending screenshot + verify double-click deduplication
            if prefix == 'desktop':
                delayed = {'released': False}
                def slow_voice(route):
                    time.sleep(0.9)
                    route.continue_()
                page.route(f'**/api/patterns/{self.vehicle.pk}/chat/send-voice/**', slow_voice)

            before_posts = len(voice_post_urls)
            before_db_msgs = PatternChatMessage.objects.filter(pattern=self.vehicle).count()
            # Rapid genuine double-click / double-tap Send
            _press(send_loc, is_mobile)
            if not is_mobile:
                try:
                    send_loc.click(force=True, timeout=150)
                except Exception:
                    pass
            if prefix == 'desktop':
                page.wait_for_timeout(200)
                sending_snap = page.evaluate("""() => {
                    const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                    return {
                        sendDisabled: sr.querySelector('#chatPreviewSend').disabled,
                        discardDisabled: sr.querySelector('#chatPreviewDiscard').disabled,
                        status: sr.querySelector('#chatComposerStatus').textContent,
                    };
                }""")
                self.assertTrue(sending_snap['sendDisabled'])
                self.assertTrue(sending_snap['discardDisabled'])
                page.screenshot(path=str(ARTIFACT_DIR / 'bug015_fixed_desktop_sending.png'))
                page.unroute(f'**/api/patterns/{self.vehicle.pk}/chat/send-voice/**')

            page.wait_for_function("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                    && getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display === 'none';
            }""")
            self.assertEqual(len(voice_post_urls) - before_posts, 1)
            self.assertEqual(PatternChatMessage.objects.filter(pattern=self.vehicle).count(), before_db_msgs + 1)
            ctx.close()

    def test_idle_30s_zero_flicker_audio_preservation_out_of_order_and_live_sync(self):
        ctx = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page = ctx.new_page()
        console_errors = []
        page.on('console', lambda m: console_errors.append(m.text) if m.type == 'error' else None)

        page.add_init_script("""
            window.__bug015Timers = [];
            const origSetInt = window.setInterval;
            window.setInterval = function(fn, ms) {
                const id = origSetInt.apply(this, arguments);
                window.__bug015Timers.push({ id, ms, active: true });
                return id;
            };
            const origClrInt = window.clearInterval;
            window.clearInterval = function(id) {
                const found = window.__bug015Timers.find(t => t.id === id);
                if (found) found.active = false;
                return origClrInt.apply(this, arguments);
            };
        """)

        page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page.wait_for_load_state('networkidle')
        page.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page)
        page.wait_for_timeout(1200)

        # Scroll up, focus textarea with unsent draft + caret, open emoji picker, start feed voice playback, observe 31s
        page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            const msgs = sr.querySelector('#patternChatMessages');
            msgs.scrollTop = 10;
            const voiceBubble = sr.querySelector('.bubble-voice');
            voiceBubble.querySelector('.voice-play-btn').click();
            sr.querySelector('#chatEmojiBtn').click();

            const ta = sr.querySelector('#chatInputText');
            ta.focus();
            ta.value = 'Inspect stitch';
            ta.selectionStart = ta.selectionEnd = 7;

            window.__idleProbe = {
                mutations: 0,
                animStarts: 0,
                firstBubbleRef: msgs.querySelector('.chat-bubble'),
                voiceBubbleRef: voiceBubble,
                preScrollTop: msgs.scrollTop,
                pollCount: 0,
            };
            sr.addEventListener('animationstart', e => {
                if (e.animationName === 'fadeInBubble') window.__idleProbe.animStarts++;
            });
            new MutationObserver(recs => {
                window.__idleProbe.mutations += recs.length;
            }).observe(msgs, { childList: true, subtree: true });
        }""")
        poll_requests = []
        page.on('request', lambda req: poll_requests.append(req.url) if f'/api/patterns/{self.vehicle.pk}/chat/' == req.url.split('localhost')[-1].split(':', 1)[-1].lstrip('0123456789') else None)

        page.wait_for_timeout(31200)

        idle_result = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            const msgs = sr.querySelector('#patternChatMessages');
            const ta = sr.querySelector('#chatInputText');
            const vb = sr.querySelector('.bubble-voice');
            return {
                mutations: window.__idleProbe.mutations,
                animStarts: window.__idleProbe.animStarts,
                firstBubbleSame: msgs.querySelector('.chat-bubble') === window.__idleProbe.firstBubbleRef,
                voiceBubbleSame: vb === window.__idleProbe.voiceBubbleRef,
                voiceConnected: vb.isConnected,
                scrollTop: msgs.scrollTop,
                focused: sr.activeElement === ta,
                draft: ta.value,
                caret: ta.selectionStart,
                emojiOpen: !sr.querySelector('#chatEmojiPopover').hidden,
                activeChatPollTimers: window.__bug015Timers.filter(t => t.active && t.ms === 3500).length,
            };
        }""")
        self.assertEqual(idle_result['mutations'], 0)
        self.assertEqual(idle_result['animStarts'], 0)
        self.assertTrue(idle_result['firstBubbleSame'])
        self.assertTrue(idle_result['voiceBubbleSame'])
        self.assertTrue(idle_result['voiceConnected'])
        self.assertEqual(idle_result['scrollTop'], 10)
        self.assertTrue(idle_result['focused'])
        self.assertEqual(idle_result['draft'], 'Inspect stitch')
        self.assertEqual(idle_result['caret'], 7)
        self.assertTrue(idle_result['emojiOpen'])
        self.assertEqual(idle_result['activeChatPollTimers'], 1)
        self.assertGreaterEqual(len(poll_requests), 7)

        # Live incoming text & voice from CAD while scrolled up -> scrollTop stays 10, existing bubbles preserved, ONLY new messages animate!
        incoming1 = send_pattern_text(self.vehicle, self.cad, 'CAD incoming live message')
        page.wait_for_timeout(4200)
        after_incoming = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            const msgs = sr.querySelector('#patternChatMessages');
            return {
                firstBubbleSame: msgs.querySelector('.chat-bubble') === window.__idleProbe.firstBubbleRef,
                voiceBubbleSame: sr.querySelector('.bubble-voice') === window.__idleProbe.voiceBubbleRef,
                scrollTop: msgs.scrollTop,
                animStarts: window.__idleProbe.animStarts,
                text: msgs.textContent,
            };
        }""")
        self.assertTrue(after_incoming['firstBubbleSame'])
        self.assertTrue(after_incoming['voiceBubbleSame'])
        self.assertEqual(after_incoming['scrollTop'], 10)
        self.assertEqual(after_incoming['animStarts'], 1)
        self.assertIn('CAD incoming live message', after_incoming['text'])

        # Edit & then Delete incoming message -> updates only target bubble cleanly
        edit_pattern_text(incoming1['id'], self.cad, 'CAD edited live message')
        page.wait_for_timeout(4200)
        edit_snap = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            const msgs = sr.querySelector('#patternChatMessages');
            return {
                firstBubbleSame: msgs.querySelector('.chat-bubble') === window.__idleProbe.firstBubbleRef,
                text: msgs.textContent,
            };
        }""")
        self.assertTrue(edit_snap['firstBubbleSame'])
        self.assertIn('CAD edited live message', edit_snap['text'])

        delete_pattern_message(incoming1['id'], self.cad)
        send_pattern_voice(self.vehicle, self.ptm, SimpleUploadedFile('ptm_incoming.wav', _wav_bytes(1.0), content_type='audio/wav'))
        page.wait_for_timeout(4200)
        del_voice_snap = page.evaluate("""(delId) => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            const msgs = sr.querySelector('#patternChatMessages');
            const target = msgs.querySelector(`.chat-bubble[data-message-id="${delId}"]`);
            return {
                firstBubbleSame: msgs.querySelector('.chat-bubble') === window.__idleProbe.firstBubbleRef,
                targetDeletedText: target?.textContent || '',
                voiceCount: msgs.querySelectorAll('.bubble-voice').length,
            };
        }""", incoming1['id'])
        self.assertTrue(del_voice_snap['firstBubbleSame'])
        self.assertIn('This message was deleted', del_voice_snap['targetDeletedText'])
        self.assertEqual(del_voice_snap['voiceCount'], 2)

        # Delayed out-of-order poll must NEVER overwrite a fresher local send
        held = {'route': None, 'stale_body': None}
        def hold_stale_poll(route):
            if route.request.method == 'GET' and held['stale_body'] is None:
                resp = page.request.fetch(route.request)
                held['stale_body'] = resp.body()
                held['route'] = route
                return
            route.continue_()
        page.route(f'**/api/patterns/{self.vehicle.pk}/chat/', hold_stale_poll)
        page.wait_for_timeout(4000)
        if held['route'] is not None:
            page.evaluate("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                const ta = sr.querySelector('#chatInputText');
                ta.value = 'OutOfOrderMustSurvive';
                ta.dispatchEvent(new Event('input'));
                sr.querySelector('#chatActionBtn').click();
            }""")
            page.wait_for_function("""() => {
                const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                return sr.querySelector('#patternChatMessages').textContent.includes('OutOfOrderMustSurvive');
            }""")
            held['route'].fulfill(status=200, content_type='application/json', body=held['stale_body'])
            page.wait_for_timeout(300)
            self.assertTrue(page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#patternChatMessages').textContent.includes('OutOfOrderMustSurvive')"))
        page.unroute(f'**/api/patterns/{self.vehicle.pk}/chat/')

        # Scroll to bottom -> another incoming message auto-scrolls smoothly
        page.evaluate("""() => {
            const msgs = document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#patternChatMessages');
            msgs.scrollTop = msgs.scrollHeight;
        }""")
        send_pattern_text(self.vehicle, self.ptm, 'PTM bottom auto-scroll check')
        page.wait_for_timeout(4200)
        at_bottom = page.evaluate("""() => {
            const msgs = document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#patternChatMessages');
            return (msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight) < 20 && msgs.textContent.includes('PTM bottom auto-scroll check');
        }""")
        self.assertTrue(at_bottom)

        # Transient 500 poll failure does not clear existing chat
        fail_poll = {'on': True}
        def poll_fail(route):
            if fail_poll['on']:
                fail_poll['on'] = False
                route.fulfill(status=500, body='err')
            else:
                route.continue_()
        page.route(f'**/api/patterns/{self.vehicle.pk}/chat/', poll_fail)
        page.wait_for_timeout(4200)
        self.assertGreaterEqual(page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelectorAll('.chat-bubble').length"), 14)
        page.unroute(f'**/api/patterns/{self.vehicle.pk}/chat/')

        # Hidden-tab pauses polling; restoring tab visibility triggers immediate resume sync cleanly
        hidden_poll_count = {'before': len(poll_requests)}
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_timeout(4100)
        self.assertEqual(len(poll_requests), hidden_poll_count['before'])
        send_pattern_text(self.vehicle, self.ptm, 'Visible-restore immediate sync')
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return sr.querySelector('#patternChatMessages').textContent.includes('Visible-restore immediate sync');
        }""")
        self.assertTrue(page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#patternChatMessages .chat-bubble') === window.__idleProbe.firstBubbleRef"))

        # Switch to empty pattern S0162 -> zero leaked messages + zero mutations across 8s empty polling
        page.evaluate("window.closeDesignComparison(true)")
        page.wait_for_timeout(200)
        # Timer cleaned up on close!
        self.assertEqual(page.evaluate("window.__bug015Timers.filter(t => t.active && t.ms === 3500).length"), 0)

        page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle_empty.pk}&subwindow=patterns")
        page.wait_for_load_state('networkidle')
        page.evaluate(f"window.openDesignComparison({self.empty_design.pk})")
        page.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page)
        page.wait_for_timeout(800)
        page.evaluate("""() => {
            const msgs = document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#patternChatMessages');
            window.__emptyMut = 0;
            window.__emptyEl = msgs.querySelector('.chat-empty-state');
            new MutationObserver(() => { window.__emptyMut++; }).observe(msgs, { childList: true, subtree: true });
        }""")
        page.wait_for_timeout(7800)
        self.assertEqual(page.evaluate("window.__emptyMut"), 0)
        self.assertTrue(page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('.chat-empty-state') === window.__emptyEl"))
        self.assertFalse(page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#patternChatMessages').textContent.includes('headrest stitching')"))
        # Exclude the intentional simulated 500 poll failure console line; zero 404 or runtime JS errors allowed
        unexpected_errors = [err for err in console_errors if '500 (Internal Server Error)' not in err]
        self.assertEqual(unexpected_errors, [])
        ctx.close()

    def test_bug014_reset_preserves_composer_preview_and_verifies_chat_rbac(self):
        # Approve CAD & PTM on latest upload (design2) so BUG-014 undo buttons render immediately
        record_design_review_decision(self.design2, self.cad, 'approved', 'Initial CAD approval', change_type='minor')
        record_design_review_decision(self.design2, self.ptm, 'approved', 'Initial PTM approval', change_type='minor')
        wav_b64 = base64.b64encode(_wav_bytes(2.0)).decode('ascii')

        ctx = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page = ctx.new_page()
        page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page.wait_for_load_state('networkidle')
        # Undo/Reset buttons must NOT appear on Pattern Master table / uploaded design cards before entering comparison workflow
        self.assertEqual(page.locator('[data-reset-stage-btn]').count(), 0)
        page.evaluate(f"window.openDesignComparison({self.design2.pk})")
        page.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page)
        page.wait_for_function("() => Boolean(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('.bubble-voice .voice-play-btn'))")
        _install_controlled_recorder_mock(page, wav_b64=wav_b64)

        # Reset #1 (CAD on design2): Active recording + unsent draft + message host MUST survive unchanged
        page.evaluate("window.__bug015PreResetMsgHost = document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#patternChatMessages');")
        page.locator('[data-comparison-pattern-chat] #chatActionBtn').click()
        page.wait_for_timeout(200)
        page.evaluate("""(designId) => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            sr.querySelector('#chatInputText').value = 'Draft survives reset too';
            const entry = document.querySelector(`[data-approval-file="${designId}"]`);
            entry.shadowRoot.querySelector('[data-reset-stage-btn="cad"]').click();
        }""", self.design2.pk)
        page.wait_for_timeout(150)
        page.evaluate("""(designId) => {
            const entry = document.querySelector(`[data-approval-file="${designId}"]`);
            entry.shadowRoot.querySelector('[name="reason"]').value = 'Check CAD reset during active recording';
            entry.shadowRoot.querySelector('[data-reset-submit]').click();
        }""", self.design2.pk)
        page.wait_for_timeout(1000)
        self.assertTrue(DesignApprovalResetAudit.objects.filter(design_image=self.design2, stage='CAD').exists())
        coexist_rec = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return {
                recDisplay: getComputedStyle(sr.querySelector('#chatRecordingBar')).display,
                draft: sr.querySelector('#chatInputText').value,
                sameMsgRegion: sr.querySelector('#patternChatMessages') === window.__bug015PreResetMsgHost,
            };
        }""")
        self.assertEqual(coexist_rec['recDisplay'], 'flex')
        self.assertEqual(coexist_rec['draft'], 'Draft survives reset too')
        self.assertTrue(coexist_rec['sameMsgRegion'])

        # Reset #2 (PTM on design2): Stop to Preview via genuine pointer + start playing feed chat audio + keep draft -> ALL survive PTM reset!
        page.locator('[data-comparison-pattern-chat] #chatRecordingStop').click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
        page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            window.__bug015PlayingBubbleRef = sr.querySelector('.bubble-voice');
            window.__bug015PlayingBubbleRef.querySelector('.voice-play-btn').click();
        }""")
        page.wait_for_function("() => document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('.bubble-voice .voice-play-btn i').className.includes('fa-pause')")
        page.evaluate("""(designId) => {
            const entry = document.querySelector(`[data-approval-file="${designId}"]`);
            entry.shadowRoot.querySelector('[data-reset-stage-btn="ptm"]').click();
        }""", self.design2.pk)
        page.wait_for_timeout(150)
        page.evaluate("""(designId) => {
            const entry = document.querySelector(`[data-approval-file="${designId}"]`);
            entry.shadowRoot.querySelector('[name="reason"]').value = 'Check PTM reset preserves preview and playing audio';
            entry.shadowRoot.querySelector('[data-reset-submit]').click();
        }""", self.design2.pk)
        page.wait_for_timeout(1000)
        self.assertTrue(DesignApprovalResetAudit.objects.filter(design_image=self.design2, stage='PTM').exists())
        coexist_ptm = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            const vb = sr.querySelector('.bubble-voice');
            return {
                prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                draft: sr.querySelector('#chatInputText').value,
                sameMsgRegion: sr.querySelector('#patternChatMessages') === window.__bug015PreResetMsgHost,
                sameBubble: vb === window.__bug015PlayingBubbleRef,
                connected: Boolean(vb && vb.isConnected),
                stillPlaying: Boolean(vb && vb.querySelector('.voice-play-btn i').className.includes('fa-pause')),
            };
        }""")
        self.assertEqual(coexist_ptm['prevDisplay'], 'flex')
        self.assertEqual(coexist_ptm['draft'], 'Draft survives reset too')
        self.assertTrue(coexist_ptm['sameMsgRegion'])
        self.assertTrue(coexist_ptm['sameBubble'])
        self.assertTrue(coexist_ptm['connected'])
        self.assertTrue(coexist_ptm['stillPlaying'])

        # Standalone approval page has zero Pattern Chat nodes and approval voice recorder remains unaffected
        page.goto(f"{self.live_server_url}{reverse('design_approval_detail', args=[self.design1.pk])}")
        page.wait_for_load_state('networkidle')
        self.assertFalse(page.evaluate("Boolean(document.querySelector('#patternChatMessages, #chatVoicePreviewBar, #chatRecordingBar'))"))
        ctx.close()

        # Backend Chat Endpoint RBAC Matrix
        list_url = reverse('pattern_chat_list_api', args=[self.vehicle.pk])
        text_url = reverse('pattern_chat_send_text_api', args=[self.vehicle.pk])
        for user in (self.admin, self.cad, self.ptm, self.ed, self.md, self.pm, self.designer):
            c = Client()
            c.force_login(user)
            self.assertEqual(c.get(list_url).status_code, 200, user.username)
            r = c.post(text_url, {'message': f'RBAC post by {user.username}'})
            self.assertEqual(r.status_code, 200, user.username)

        # Denied chat permission user must be blocked on backend endpoints
        denied_c = Client()
        denied_c.force_login(self.no_chat_user)
        self.assertEqual(denied_c.get(list_url).status_code, 403)
        self.assertEqual(denied_c.post(text_url, {'message': 'Blocked'}).status_code, 403)
        self.assertEqual(denied_c.post(reverse('pattern_chat_send_voice_api', args=[self.vehicle.pk]), {}).status_code, 403)
        self.assertEqual(denied_c.get(reverse('pattern_chat_voice_file', args=[self.feed_voice.pk])).status_code, 403)

    def test_stop_resilience_repeated_clicks_delayed_onstop_inactive_empty_and_htmx_back(self):
        wav_b64 = base64.b64encode(_wav_bytes(1.2)).decode('ascii')
        sr_host = '[data-comparison-pattern-chat]'
        ctx = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page = ctx.new_page()
        console_errors = []
        page.on('console', lambda m: console_errors.append(m.text) if m.type == 'error' else None)
        voice_posts = []
        page.on('request', lambda req: voice_posts.append(req.url) if '/chat/send-voice/' in req.url else None)

        page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page.wait_for_load_state('networkidle')
        page.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page)

        mic_loc = page.locator(f'{sr_host} #chatActionBtn')
        stop_loc = page.locator(f'{sr_host} #chatRecordingStop')
        discard_loc = page.locator(f'{sr_host} #chatPreviewDiscard')

        # 1. Repeated rapid pointer Stop clicks -> only 1 recorder.stop(), enters Preview once, 0 uploads
        _install_controlled_recorder_mock(page, wav_b64=wav_b64)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        box = stop_loc.bounding_box()
        page.mouse.click(box['x'] + 2, box['y'] + 2)
        page.mouse.click(box['x'] + box['width'] - 2, box['y'] + box['height'] - 2)
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
        self.assertEqual(page.evaluate("window.__bug015Mock.stopCalls"), 1)
        self.assertEqual(len(voice_posts), 0)
        discard_loc.click()

        # 2. Delayed MediaRecorder onstop -> enters 'stopping' synchronously, disables Stop, settles into Preview
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, stop_delay_ms=450)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        stopping_snap = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return {
                state: sr.__fabroPatternChatController.getVoiceState(),
                stopDisabled: sr.querySelector('#chatRecordingStop').disabled,
                recDisplay: getComputedStyle(sr.querySelector('#chatRecordingBar')).display,
            };
        }""")
        self.assertEqual(stopping_snap['state'], 'stopping')
        self.assertTrue(stopping_snap['stopDisabled'])
        self.assertEqual(stopping_snap['recDisplay'], 'flex')
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'", timeout=3000)
        self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)
        discard_loc.click()

        # 3. Missing/unresponsive MediaRecorder stop event -> RECORDER_STOP_TIMEOUT_MS settles cleanly into Preview
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, never_stop=True)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'", timeout=4000)
        self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)
        discard_loc.click()

        # 4a. Delayed final dataavailable event (35ms after stop) still settles cleanly into Preview
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, delayed_data_ms=35)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'", timeout=3000)
        discard_loc.click()

        # 4b. < 200-byte empty audio -> never enters Preview, releases mic, shows inline error
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, empty_audio=True)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatInputRow')).display === 'flex'")
        empty_snap = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return {
                prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                status: sr.querySelector('#chatComposerStatus').textContent,
                isError: sr.querySelector('#chatComposerStatus').classList.contains('is-error'),
            };
        }""")
        self.assertEqual(empty_snap['prevDisplay'], 'none')
        self.assertTrue(empty_snap['isError'])
        self.assertIn('empty or too short', empty_snap['status'].lower())
        self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)

        # 4c. Corrupted/incomplete audio > 200 bytes MUST be rejected cleanly without Preview
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, corrupted_audio=True)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                && sr.querySelector('#chatComposerStatus').classList.contains('is-error');
        }""")
        corrupt_snap = page.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return {
                prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                status: sr.querySelector('#chatComposerStatus').textContent,
            };
        }""")
        self.assertEqual(corrupt_snap['prevDisplay'], 'none')
        self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)

        # 4d. Zero-duration WAV (>200B valid header, 0 audio samples) MUST be rejected cleanly
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, zero_duration_wav=True)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                && sr.querySelector('#chatComposerStatus').classList.contains('is-error');
        }""")
        self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display"), 'none')

        # 4e. Unsupported MIME type MUST be rejected without Preview
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, mime_type='audio/x-unsupported-codec')
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                && sr.querySelector('#chatComposerStatus').classList.contains('is-error');
        }""")
        self.assertIn('not supported', page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatComposerStatus').textContent").lower())

        # 4f. Pre-inactive recorder before Stop -> clear error, mic released, never opens Preview
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, pre_inactive=True)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                && sr.querySelector('#chatComposerStatus').classList.contains('is-error');
        }""")
        self.assertIn('unexpectedly', page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatComposerStatus').textContent").lower())
        self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)

        # 4g. Unexpected mid-recording stop event -> clears interval, releases mic, shows clear error
        _install_controlled_recorder_mock(page, wav_b64=wav_b64)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        page.evaluate("window.__bug015Mock.triggerUnexpectedStop()")
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                && sr.querySelector('#chatComposerStatus').classList.contains('is-error');
        }""")
        self.assertIn('stopped unexpectedly', page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatComposerStatus').textContent").lower())
        self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)

        # 4h. Microphone track ending unexpectedly -> releases mic, resets to Idle with clear error
        _install_controlled_recorder_mock(page, wav_b64=wav_b64)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        page.evaluate("window.__bug015Mock.triggerTrackEnded()")
        page.wait_for_function("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return getComputedStyle(sr.querySelector('#chatInputRow')).display === 'flex'
                && sr.querySelector('#chatComposerStatus').classList.contains('is-error');
        }""")
        self.assertIn('ended unexpectedly', page.evaluate("document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatComposerStatus').textContent").lower())
        self.assertGreaterEqual(page.evaluate("window.__bug015Mock.trackStopCalls"), 1)

        # 4i. Navigation/viewer close while 'stopping' -> cleanly aborts without Preview, upload, or errors
        _install_controlled_recorder_mock(page, wav_b64=wav_b64, stop_delay_ms=600)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("() => document.querySelector('[data-comparison-pattern-chat]')?.shadowRoot?.__fabroPatternChatController?.getVoiceState() === 'stopping'")
        page.evaluate("window.closeDesignComparison(true)")
        page.wait_for_timeout(800)
        self.assertEqual(len(voice_posts), 0)

        # 5. Real HTMX navigation (a[hx-get] swap + htmx:historyRestore via go_back) / fallback navigation -> single binding
        prev_url = page.url
        hx_target = page.evaluate("""() => {
            const links = Array.from(document.querySelectorAll('a[hx-get]')).filter(a => {
                const href = a.getAttribute('href') || '';
                const r = a.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && href.startsWith('/') && !href.includes('logout');
            });
            return links.length ? links[0].getAttribute('hx-get') : '';
        }""")
        if hx_target:
            page.locator(f'a[hx-get="{hx_target}"]').first.click()
            page.wait_for_function("prev => location.href !== prev", arg=prev_url)
            page.go_back()
            page.wait_for_function("prev => location.href === prev", arg=prev_url)
            page.wait_for_timeout(200)
        else:
            page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle_empty.pk}&subwindow=patterns")
            page.wait_for_load_state('networkidle')
            page.go_back()
            page.wait_for_load_state('networkidle')
        page.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page)
        _install_controlled_recorder_mock(page, wav_b64=wav_b64)
        mic_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_loc.click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
        self.assertEqual(page.evaluate("window.__bug015Mock.stopCalls"), 1)
        self.assertEqual(len(voice_posts), 0)
        self.assertEqual(console_errors, [])
        ctx.close()

    def test_mixed_asset_compatibility_recovery_and_failure_without_reload_loop(self):
        wav_b64 = base64.b64encode(_wav_bytes(1.2)).decode('ascii')
        stale_js_body = """
            window.fabroInitPatternChat = function(root) {
                if (root) root.__stalePreOptionBExecuted = (root.__stalePreOptionBExecuted || 0) + 1;
                return { reload: function(){}, updateAccess: function(){}, destroy: function(){} };
            };
        """

        # Case A: Initial cached script is stale pre-Option-B JS; recovery script returns updated controller
        ctx = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page = ctx.new_page()
        loads = []
        page.on('load', lambda: loads.append('load'))
        intercept_state = {'served_stale': False}

        def handle_pattern_chat_recovery(route):
            if not intercept_state['served_stale']:
                intercept_state['served_stale'] = True
                route.fulfill(status=200, content_type='application/javascript', body=stale_js_body)
            else:
                route.continue_()

        page.route('**/static/management/js/pattern_chat*.js*', handle_pattern_chat_recovery)
        page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page.wait_for_load_state('networkidle')
        page.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page)

        recovered = page.evaluate("""() => {
            const host = document.querySelector('[data-comparison-pattern-chat]');
            const sr = host && host.shadowRoot;
            return {
                staleRan: Boolean((host && host.__stalePreOptionBExecuted) || (sr && sr.__stalePreOptionBExecuted)),
                version: window.fabroInitPatternChat && window.fabroInitPatternChat.CONTRACT_VERSION,
                ctrlVersion: sr && sr.__fabroPatternChatController && sr.__fabroPatternChatController.contractVersion,
            };
        }""")
        self.assertFalse(recovered['staleRan'])
        self.assertEqual(recovered['version'], 'bug015-voice-preview-v2')
        self.assertEqual(recovered['ctrlVersion'], 'bug015-voice-preview-v2')
        self.assertEqual(len(loads), 1)

        # Verify recovered controller Stop works via genuine pointer edge click
        _install_controlled_recorder_mock(page, wav_b64=wav_b64)
        page.locator('[data-comparison-pattern-chat] #chatActionBtn').click()
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        stop_box = page.locator('[data-comparison-pattern-chat] #chatRecordingStop').bounding_box()
        page.mouse.click(stop_box['x'] + 2, stop_box['y'] + 2)
        page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
        ctx.close()

        # Case B: Both initial & recovery return incompatible JS -> clear notice, stale Stop NEVER bound, zero reload loop
        ctx2 = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page2 = ctx2.new_page()
        loads2 = []
        page2.on('load', lambda: loads2.append('load'))
        page2.route('**/static/management/js/pattern_chat*.js*', lambda r: r.fulfill(status=200, content_type='application/javascript', body=stale_js_body))
        page2.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page2.wait_for_load_state('networkidle')
        page2.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page2.wait_for_selector('#designComparisonViewer[open]')
        page2.wait_for_function("""() => {
            const notice = document.querySelector('[data-comparison-pattern-chat]')?.shadowRoot?.querySelector('[data-chat-compat-notice]');
            return Boolean(notice && notice.textContent.toLowerCase().includes('refresh'));
        }""")
        fail_snap = page2.evaluate("""() => {
            const host = document.querySelector('[data-comparison-pattern-chat]');
            const sr = host && host.shadowRoot;
            const notice = sr ? sr.querySelector('[data-chat-compat-notice]') : null;
            return {
                noticeText: notice ? notice.textContent.trim() : '',
                staleRan: Boolean((host && host.__stalePreOptionBExecuted) || (sr && sr.__stalePreOptionBExecuted)),
                hasCtrl: Boolean(sr && sr.__fabroPatternChatController),
            };
        }""")
        self.assertIn('refresh', fail_snap['noticeText'].lower())
        self.assertFalse(fail_snap['staleRan'])
        self.assertFalse(fail_snap['hasCtrl'])
        self.assertEqual(len(loads2), 1)
        ctx2.close()

        # Case C: Updated pattern_chat.js mounted onto legacy HTML missing #chatVoicePreviewBar -> text draft preserved, voice safely blocked
        ctx3 = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page3 = ctx3.new_page()
        page3.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page3.wait_for_load_state('networkidle')
        legacy_html_res = page3.evaluate("""(patternId) => {
            const host = document.createElement('div');
            const sr = host.attachShadow({ mode: 'open' });
            sr.innerHTML = `
                <div class="comparison-pattern-chat-container">
                    <div id="patternChatMiddleRegion"><div id="patternChatMessages"></div></div>
                    <div id="patternChatBottomRegion">
                        <div id="chatComposerStatus" class="chat-composer-status" hidden></div>
                        <div id="chatRecordingBar" hidden><button id="chatRecordingSend" type="button"></button></div>
                        <div id="chatInputRow">
                            <textarea id="chatInputText"></textarea>
                            <button id="chatActionBtn" type="button"><i class="fas fa-microphone"></i></button>
                        </div>
                    </div>
                </div>
            `;
            document.body.appendChild(host);
            const ac = new AbortController();
            const testScope = {
                signal: ac.signal,
                listen(el, ev, fn, opts) { el.addEventListener(ev, fn, { ...(opts || {}), signal: ac.signal }); },
            };
            const ctrl = window.fabroInitPatternChat(sr, testScope, {
                patternId: patternId,
                canViewChat: true,
                canSendText: true,
                canSendVoice: true,
                chatContract: 'legacy-v1',
            });
            const micDisabledWhenEmpty = sr.querySelector('#chatActionBtn').disabled;
            const statusText = sr.querySelector('#chatComposerStatus').textContent;
            const ta = sr.querySelector('#chatInputText');
            ta.value = 'Draft stays safe';
            ta.dispatchEvent(new Event('input', { bubbles: true }));
            const sendDisabledWithText = sr.querySelector('#chatActionBtn').disabled;
            return {
                compatible: ctrl.isVoiceCompatible(),
                voiceState: ctrl.getVoiceState(),
                micDisabledWhenEmpty,
                statusText,
                draft: ta.value,
                sendDisabledWithText,
            };
        }""", self.vehicle.pk)
        self.assertFalse(legacy_html_res['compatible'])
        self.assertEqual(legacy_html_res['voiceState'], 'idle')
        self.assertTrue(legacy_html_res['micDisabledWhenEmpty'])
        self.assertIn('refresh', legacy_html_res['statusText'].lower())
        self.assertEqual(legacy_html_res['draft'], 'Draft stays safe')
        self.assertFalse(legacy_html_res['sendDisabledWithText'])
        ctx3.close()

    def test_collectstatic_manifest_hashed_chat_assets_contract(self):
        from django.utils.functional import empty as empty_lazy

        with TemporaryDirectory(prefix='bug015-static-') as tmp_static:
            manifest_storages = {
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
            }
            try:
                with override_settings(DEBUG=False, STATIC_ROOT=tmp_static, STORAGES=manifest_storages):
                    django_static_storage.staticfiles_storage._wrapped = empty_lazy
                    call_command('collectstatic', interactive=False, clear=True, verbosity=0)

                    c = Client()
                    c.force_login(self.admin)
                    page_resp = c.get(f"{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
                    self.assertEqual(page_resp.status_code, 200)
                    page_html = page_resp.content.decode('utf-8')
                    self.assertRegex(page_html, r'pattern_chat\.[0-9a-f]+\.js')
                    self.assertRegex(page_html, r'design_comparison\.[0-9a-f]+\.js')

                    frag_resp = c.get(f"{reverse('design_approval_detail', args=[self.design1.pk])}?workspace=comparison")
                    self.assertEqual(frag_resp.status_code, 200)
                    frag_html = frag_resp.content.decode('utf-8')
                    self.assertIn('data-chat-contract="bug015-voice-preview-v2"', frag_html)
                    self.assertRegex(frag_html, r'data-pattern-chat-js="[^"]*pattern_chat\.[0-9a-f]+\.js[^"]*"')
                    self.assertRegex(frag_html, r'data-pattern-chat-css="[^"]*pattern_chat\.[0-9a-f]+\.css[^"]*"')
            finally:
                django_static_storage.staticfiles_storage._wrapped = empty_lazy

    def test_accidental_send_prevention_layout_intervals_touch_and_keyboard(self):
        wav_b64 = base64.b64encode(_wav_bytes(1.2)).decode('ascii')
        sr_host = '[data-comparison-pattern-chat]'

        for vp, is_mobile in [
            ({'width': 1440, 'height': 900}, False),
            ({'width': 390, 'height': 844}, True),
        ]:
            ctx = self._new_context(self.admin, vp, has_touch=is_mobile)
            page = ctx.new_page()
            voice_posts = []
            page.on('request', lambda req: voice_posts.append(req.url) if '/chat/send-voice/' in req.url else None)

            page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
            page.wait_for_load_state('networkidle')
            page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            page.wait_for_selector('#designComparisonViewer[open]')
            if is_mobile:
                page.locator('[data-mobile-side="approval"]').tap()
            _wait_for_shared_chat_root(page)
            _install_controlled_recorder_mock(page, wav_b64=wav_b64)

            mic_loc = page.locator(f'{sr_host} #chatActionBtn')
            stop_loc = page.locator(f'{sr_host} #chatRecordingStop')
            discard_loc = page.locator(f'{sr_host} #chatPreviewDiscard')
            send_loc = page.locator(f'{sr_host} #chatPreviewSend')

            # 1. Verify structural layout separation: #chatRecordingStop never overlaps #chatPreviewDiscard or #chatPreviewSend
            _press(mic_loc, is_mobile)
            page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
            stop_box = stop_loc.bounding_box()
            _press(stop_loc, is_mobile)
            page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
            discard_box = discard_loc.bounding_box()
            send_box = send_loc.bounding_box()

            stop_left, stop_right = stop_box['x'], stop_box['x'] + stop_box['width']
            self.assertLess(stop_right, discard_box['x'], f'Stop right ({stop_right}) must not overlap Discard left ({discard_box["x"]})')
            self.assertLess(stop_right, send_box['x'], f'Stop right ({stop_right}) must not overlap Send left ({send_box["x"]})')
            _press(discard_loc, is_mobile)

            # 2. Test repeated clicks/taps at Stop coordinates across intervals: 100, 250, 320, 500, 750, 1000 ms
            intervals_ms = (100, 250, 320, 500, 750, 1000) if not is_mobile else (100, 500, 1000)
            for delay_ms in intervals_ms:
                _press(mic_loc, is_mobile)
                page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
                box = stop_loc.bounding_box()
                cx, cy = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
                if is_mobile:
                    page.touchscreen.tap(cx, cy)
                    page.wait_for_timeout(delay_ms)
                    page.touchscreen.tap(cx, cy)
                else:
                    page.mouse.click(cx, cy)
                    page.wait_for_timeout(delay_ms)
                    page.mouse.click(cx, cy)
                page.wait_for_timeout(120)
                snap = page.evaluate("""() => {
                    const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                    return {
                        prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                        voiceState: sr.__fabroPatternChatController.getVoiceState(),
                    };
                }""")
                self.assertEqual(snap['prevDisplay'], 'flex', f'Preview disappeared after {delay_ms}ms interval')
                self.assertEqual(snap['voiceState'], 'preview')
                self.assertEqual(len(voice_posts), 0, f'Accidental upload triggered at {delay_ms}ms!')
                _press(discard_loc, is_mobile)

            # 3. Repeated keyboard Enter & Space activation transfers focus to #chatPreviewPlay, NEVER Send
            if not is_mobile:
                for key in ('Enter', 'Space'):
                    mic_loc.click()
                    page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
                    stop_loc.focus()
                    page.keyboard.press(key)
                    page.wait_for_timeout(120)
                    page.keyboard.press(key)
                    page.wait_for_timeout(500)
                    page.keyboard.press(key)
                    kbd_snap = page.evaluate("""() => {
                        const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
                        return {
                            activeId: sr.activeElement ? sr.activeElement.id : '',
                            prevDisplay: getComputedStyle(sr.querySelector('#chatVoicePreviewBar')).display,
                        };
                    }""")
                    self.assertEqual(kbd_snap['activeId'], 'chatPreviewPlay')
                    self.assertEqual(kbd_snap['prevDisplay'], 'flex')
                    self.assertEqual(len(voice_posts), 0)
                    discard_loc.click()

            # 4. Explicit user-controlled Send still uploads exactly 1 message cleanly
            _press(mic_loc, is_mobile)
            page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
            _press(stop_loc, is_mobile)
            page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
            _press(send_loc, is_mobile)
            page.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatInputRow')).display === 'flex'")
            self.assertEqual(len(voice_posts), 1)
            ctx.close()

    def test_historical_asset_compatibility_matrix(self):
        wav_b64 = base64.b64encode(_wav_bytes(1.2)).decode('ascii')
        repo_root = Path(__file__).resolve().parent.parent

        def git_blob(rev, rel_path):
            return subprocess.check_output(
                ['git', '-C', str(repo_root), 'show', f'{rev}:{rel_path}'],
                text=True,
                encoding='utf-8',
            )

        rev_0545 = '0545e02b2217fa3007e50543c0766277612f292a'
        rev_58dc = '58dc1d21ddc9d723a6138b98460e6b66134bd754'

        assets = {
            '0545_comp_js': git_blob(rev_0545, 'management/static/management/js/design_comparison.js'),
            '0545_chat_js': git_blob(rev_0545, 'management/static/management/js/pattern_chat.js'),
            '0545_chat_css': git_blob(rev_0545, 'management/static/management/css/pattern_chat.css'),
            '58dc_comp_js': git_blob(rev_58dc, 'management/static/management/js/design_comparison.js'),
            '58dc_chat_js': git_blob(rev_58dc, 'management/static/management/js/pattern_chat.js'),
            '58dc_chat_css': git_blob(rev_58dc, 'management/static/management/css/pattern_chat.css'),
        }

        # Scenario 1 & 2: New comparison JS + stale historical pattern_chat.js (both 0545e02 and 58dc1d21) -> auto-recovers cleanly
        for label, stale_js in (('0545e02', assets['0545_chat_js']), ('58dc1d21', assets['58dc_chat_js'])):
            ctx = self._new_context(self.admin, {'width': 1280, 'height': 850})
            page = ctx.new_page()
            served = {'stale_once': False}

            def route_chat_js(route):
                if not served['stale_once']:
                    served['stale_once'] = True
                    route.fulfill(status=200, content_type='application/javascript', body=stale_js)
                else:
                    route.continue_()

            page.route('**/static/management/js/pattern_chat*.js*', route_chat_js)
            page.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
            page.wait_for_load_state('networkidle')
            page.evaluate(f"window.openDesignComparison({self.design1.pk})")
            page.wait_for_selector('#designComparisonViewer[open]')
            _wait_for_shared_chat_root(page)
            ctrl_ver = page.evaluate("document.querySelector('[data-comparison-pattern-chat]')?.shadowRoot?.__fabroPatternChatController?.contractVersion")
            self.assertEqual(ctrl_ver, 'bug015-voice-preview-v2', f'Failed auto-recovery from {label} chat JS')
            ctx.close()

        # Scenario 3: Completely stale 0545e02 open tab (comp JS + chat JS + chat CSS) fetching NEW Follow-up A approval HTML
        # Must NEVER crash or accidentally upload audio! (Stop does nothing until manual F5 refresh.)
        ctx3 = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page3 = ctx3.new_page()
        voice_posts3 = []
        page3.on('request', lambda req: voice_posts3.append(req.url) if '/chat/send-voice/' in req.url else None)
        page3.route('**/static/management/js/design_comparison*.js*', lambda r: r.fulfill(status=200, content_type='application/javascript', body=assets['0545_comp_js']))
        page3.route('**/static/management/js/pattern_chat*.js*', lambda r: r.fulfill(status=200, content_type='application/javascript', body=assets['0545_chat_js']))
        page3.route('**/static/management/css/pattern_chat*.css*', lambda r: r.fulfill(status=200, content_type='text/css', body=assets['0545_chat_css']))
        page3.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page3.wait_for_load_state('networkidle')
        page3.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page3.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page3)
        _install_controlled_recorder_mock(page3, wav_b64=wav_b64)
        page3.locator('[data-comparison-pattern-chat] #chatActionBtn').click()
        page3.wait_for_timeout(400)
        page3.locator('[data-comparison-pattern-chat] #chatRecordingStop').click()
        page3.wait_for_timeout(300)
        self.assertEqual(len(voice_posts3), 0, 'Completely stale 0545e02 tab + new HTML must never accidentally upload')
        ctx3.close()

        # Scenario 4: Stale 58dc1d21 open tab (comp JS + chat JS + chat CSS) fetching NEW Follow-up A approval HTML
        # Center Stop reaches preview cleanly with 0 uploads; outer (x+2, y+2) edge misses 28x28 button cleanly without uploading.
        ctx4 = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page4 = ctx4.new_page()
        voice_posts4 = []
        page4.on('request', lambda req: voice_posts4.append(req.url) if '/chat/send-voice/' in req.url else None)
        page4.route('**/static/management/js/design_comparison*.js*', lambda r: r.fulfill(status=200, content_type='application/javascript', body=assets['58dc_comp_js']))
        page4.route('**/static/management/js/pattern_chat*.js*', lambda r: r.fulfill(status=200, content_type='application/javascript', body=assets['58dc_chat_js']))
        page4.route('**/static/management/css/pattern_chat*.css*', lambda r: r.fulfill(status=200, content_type='text/css', body=assets['58dc_chat_css']))
        page4.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page4.wait_for_load_state('networkidle')
        page4.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page4.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page4)
        _install_controlled_recorder_mock(page4, wav_b64=wav_b64)
        page4.locator('[data-comparison-pattern-chat] #chatActionBtn').click()
        page4.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatRecordingBar')).display === 'flex'")
        page4.locator('[data-comparison-pattern-chat] #chatRecordingStop').click()
        page4.wait_for_function("() => getComputedStyle(document.querySelector('[data-comparison-pattern-chat]').shadowRoot.querySelector('#chatVoicePreviewBar')).display === 'flex'")
        self.assertEqual(len(voice_posts4), 0)
        ctx4.close()

        # Scenario 5: New viewer JS + New chat JS fetching legacy 0545e02 HTML (no #chatVoicePreviewBar, no data-chat-contract)
        ctx5 = self._new_context(self.admin, {'width': 1280, 'height': 850})
        page5 = ctx5.new_page()
        voice_posts5 = []
        page5.on('request', lambda req: voice_posts5.append(req.url) if '/chat/send-voice/' in req.url else None)

        def strip_preview_from_approval_html(route):
            resp = route.fetch()
            html = resp.text()
            # Transform Follow-up A approval HTML into legacy 0545e02 contract-less / preview-less DOM shape
            html = html.replace('data-chat-contract="bug015-voice-preview-v2"', '')
            html = html.replace('id="chatRecordingStop"', 'id="chatRecordingSend"')
            html = html.replace('id="chatVoicePreviewBar"', 'id="legacyRemovedPreviewBar" style="display:none"')
            html = html.replace('id="chatPreviewPlay"', 'id="legacyRemovedPlay"')
            html = html.replace('id="chatPreviewDiscard"', 'id="legacyRemovedDiscard"')
            html = html.replace('id="chatPreviewSend"', 'id="legacyRemovedSend"')
            route.fulfill(response=resp, body=html)

        page5.route('**/design-approvals/**', strip_preview_from_approval_html)
        page5.goto(f"{self.live_server_url}{reverse('car_details')}?vehicle={self.vehicle.pk}&subwindow=patterns")
        page5.wait_for_load_state('networkidle')
        page5.evaluate(f"window.openDesignComparison({self.design1.pk})")
        page5.wait_for_selector('#designComparisonViewer[open]')
        _wait_for_shared_chat_root(page5)
        legacy_snap = page5.evaluate("""() => {
            const sr = document.querySelector('[data-comparison-pattern-chat]').shadowRoot;
            return {
                compatible: sr.__fabroPatternChatController.isVoiceCompatible(),
                micDisabled: sr.querySelector('#chatActionBtn').disabled,
                statusText: sr.querySelector('#chatComposerStatus').textContent,
            };
        }""")
        self.assertFalse(legacy_snap['compatible'])
        self.assertTrue(legacy_snap['micDisabled'])
        self.assertIn('refresh', legacy_snap['statusText'].lower())
        self.assertEqual(len(voice_posts5), 0)
        ctx5.close()
