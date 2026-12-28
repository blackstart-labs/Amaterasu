// Vanilla controller for the Svelte player page (web/ui/src/pages/player).
// The page renders the markup (same element IDs), sets
// window.AMATERASU_PLAYER, installs window.lucide and then loads this file,
// usually after DOMContentLoaded — so start immediately when the DOM is ready.
// Merged playback (/stream -m): split parts play as one video. Two <video>
// elements alternate; the idle one preloads the next part so the hand-off at
// a part boundary is gapless. Exposes the HTMLMediaElement surface player.js uses.
function defineMergedVideo() {
  if (customElements.get("amaterasu-merged-video")) return;
  const RELAY = ["play", "pause", "playing", "waiting", "canplay", "seeking", "ratechange"];
  const PRELOAD_AT = 25;

  class AmaterasuMergedVideo extends HTMLElement {
    constructor() {
      super();
      this.parts = [];
      this.total = 0;
      this.index = 0;
      this.loop = false;
      this.finished = false;
      this.videos = [0, 1].map(() => {
        const media = document.createElement("video");
        media.playsInline = true;
        media.preload = "metadata";
        media.style.cssText = "position:absolute;inset:0;";
        return media;
      });
      this.live = this.videos[0];
      this.videos.forEach((media) => this.bind(media));
    }

    connectedCallback() {
      // Attributes and children are only allowed once the element is attached.
      this.style.cssText = "position:relative;display:block;width:100%;height:100%;";
      if (!this.videos[0].isConnected) this.append(...this.videos);
    }

    setParts(parts, total, poster) {
      this.parts = parts.filter((part) => part && part.src);
      this.total = Number(total) || this.parts.reduce((sum, part) => sum + (part.span || 0), 0);
      if (poster) this.videos[0].poster = poster;
      this.videos[1].style.visibility = "hidden";
      this.cue(0, 0, this.videos[0]);
    }

    get idle() { return this.live === this.videos[0] ? this.videos[1] : this.videos[0]; }

    emit(type) { this.dispatchEvent(new Event(type)); }

    bind(media) {
      RELAY.forEach((type) => media.addEventListener(type, () => {
        // A part running out pauses its element, but the merged video plays on.
        if (type === "pause" && media.ended && (this.loop || this.index + 1 < this.parts.length)) return;
        if (media === this.live) this.emit(type);
      }));
      media.addEventListener("volumechange", () => { if (media === this.live) this.emit("volumechange"); });
      media.addEventListener("progress", () => { if (media === this.live) this.emit("progress"); });
      media.addEventListener("seeked", () => { if (media === this.live) this.emit("seeked"); });
      media.addEventListener("loadedmetadata", () => {
        if (media === this.live) { this.emit("loadedmetadata"); this.emit("durationchange"); }
      });
      media.addEventListener("timeupdate", () => {
        if (media !== this.live) return;
        this.emit("timeupdate");
        this.preloadNext();
      });
      media.addEventListener("ended", () => { if (media === this.live) this.advance(); });
      media.addEventListener("error", () => {
        if (media !== this.live) { media.dataset.part = ""; return; }
        // A dead part is skipped so one bad copy does not stop the whole video.
        if (this.index + 1 < this.parts.length) this.advance(!media.paused);
        else this.emit("error");
      });
    }

    cue(index, offset, media) {
      const part = this.parts[index];
      if (!part) return;
      const at = (part.trim || 0) + Math.max(0, offset);
      if (media.dataset.part !== String(index)) {
        media.dataset.part = String(index);
        media.src = part.src;
      }
      media.currentTime = at;
      if (media.readyState < 1) media.addEventListener("loadedmetadata", () => { media.currentTime = at; }, { once: true });
    }

    preloadNext() {
      const next = this.index + 1;
      if (next >= this.parts.length) return;
      const left = (this.live.duration || 0) - (this.live.currentTime || 0);
      if (Number.isFinite(left) && left < PRELOAD_AT && this.idle.dataset.part !== String(next)) {
        this.idle.preload = "auto";
        this.cue(next, 0, this.idle);
      }
    }

    switchTo(index, offset, resume) {
      const target = this.idle;
      this.cue(index, offset, target);
      const previous = this.live;
      previous.pause();
      target.volume = previous.volume;
      target.muted = previous.muted;
      target.playbackRate = previous.playbackRate;
      target.style.visibility = "";
      previous.style.visibility = "hidden";
      this.live = target;
      this.index = index;
      this.finished = false;
      if (resume) target.play().catch(() => undefined);
      if (document.pictureInPictureElement === previous) target.requestPictureInPicture().catch(() => undefined);
      this.emit("timeupdate");
      this.emit("seeked");
    }

    advance(resume = true) {
      if (this.index + 1 < this.parts.length) {
        this.switchTo(this.index + 1, 0, resume);
      } else if (this.loop) {
        this.switchTo(0, 0, true);
      } else {
        this.finished = true;
        this.emit("ended");
      }
    }

    locate(time) {
      let index = this.parts.length - 1;
      for (let at = 0; at < this.parts.length; at += 1) {
        const part = this.parts[at];
        if (time < (part.start || 0) + (part.span || 0)) { index = at; break; }
      }
      return [index, time - (this.parts[index]?.start || 0)];
    }

    get currentTime() {
      const part = this.parts[this.index];
      if (!part) return 0;
      const at = Math.max(0, (this.live.currentTime || 0) - (part.trim || 0));
      return (part.start || 0) + Math.min(at, part.span || at);
    }

    set currentTime(value) {
      const [index, offset] = this.locate(Math.max(0, Math.min(Number(value) || 0, this.total)));
      if (index === this.index) {
        this.finished = false;
        this.live.currentTime = (this.parts[index].trim || 0) + Math.max(0, offset);
      } else {
        this.switchTo(index, offset, !this.live.paused);
      }
    }

    get duration() { return this.total || NaN; }
    get paused() { return this.live.paused; }
    get ended() { return this.finished; }
    get seeking() { return this.live.seeking; }
    get readyState() { return this.live.readyState; }
    get error() { return this.live.error; }
    get videoWidth() { return this.live.videoWidth; }
    get videoHeight() { return this.live.videoHeight; }
    get src() { return this.live.currentSrc || this.live.src; }
    get poster() { return this.videos[0].poster; }
    get volume() { return this.live.volume; }
    set volume(value) { this.videos.forEach((media) => { media.volume = value; }); }
    get muted() { return this.live.muted; }
    set muted(value) { this.videos.forEach((media) => { media.muted = value; }); }
    get playbackRate() { return this.live.playbackRate; }
    set playbackRate(value) { this.videos.forEach((media) => { media.playbackRate = value; }); }

    get buffered() {
      const part = this.parts[this.index] || {};
      const shift = (part.start || 0) - (part.trim || 0);
      const ranges = this.live.buffered;
      return {
        length: ranges.length,
        start: (index) => ranges.start(index) + shift,
        end: (index) => ranges.end(index) + shift,
      };
    }

    play() {
      if (this.finished) this.currentTime = 0;
      return this.live.play();
    }

    pause() { this.live.pause(); }
    canPlayType(type) { return this.live.canPlayType(type); }
    getVideoPlaybackQuality() { return this.live.getVideoPlaybackQuality?.(); }
    requestPictureInPicture() { return this.live.requestPictureInPicture(); }

    load() {
      const at = this.currentTime;
      this.live.dataset.part = "";
      const [index, offset] = this.locate(at);
      this.index = index;
      this.cue(index, offset, this.live);
    }
  }

  customElements.define("amaterasu-merged-video", AmaterasuMergedVideo);
}

function initAmaterasuPlayer() {
  try {
    const config = window.AMATERASU_PLAYER || {};
    const FILE_URL = config.fileUrl || "";
    const FILE_TYPE = config.fileType || "unknown";
    const FILE_NAME = config.fileName || "";
    const FILE_SIZE = config.fileSize || "";
    const MIME_TYPE = config.mimeType || "application/octet-stream";
    const SUBTITLES = Array.isArray(config.subtitles) ? config.subtitles : [];
    const TRACKS_URL = config.tracksUrl || "";
    const REMUX_URL = TRACKS_URL.replace("/api/tracks/", "/remux/");
    // What browsers decode themselves. Other codecs play as silence, not as an error.
    const NATIVE_AUDIO = /^(aac|mp3|opus|vorbis|flac|pcm_\w+)$/;
    const PLAYLIST = config.playlist || null;
    const LOG_PREFIX = "[Amaterasu Player]";

    const absoluteStreamUrl = config.absoluteFileUrl || new URL(FILE_URL, window.location.origin).href;
    const absoluteDownloadUrl = config.absoluteDownloadUrl || new URL(config.downloadUrl || FILE_URL, window.location.origin).href;
    const mainDownload = document.getElementById("main-download-btn");
    if (mainDownload) mainDownload.href = absoluteDownloadUrl;

    function showToast(message, icon = "info", duration = 2500) {
      const stack = document.getElementById("player-toasts");
      if (!stack) return;
      stack.replaceChildren();
      const toast = document.createElement("div");
      toast.className = "am-toast";
      toast.innerHTML = `<i data-lucide="${icon}"></i><span></span>`;
      toast.querySelector("span").textContent = message;
      stack.appendChild(toast);
      if (window.lucide) window.lucide.createIcons();
      window.setTimeout(() => {
        toast.classList.add("is-leaving");
        window.setTimeout(() => toast.remove(), 220);
      }, duration);
    }
    window.showToast = showToast;

    function copyDownloadUrl() {
      const text = absoluteDownloadUrl;
      if (navigator.clipboard && window.isSecureContext) {
        return navigator.clipboard.writeText(text).then(() => showToast("Download URL copied", "copy"));
      }
      const input = document.createElement("textarea");
      input.value = text;
      input.setAttribute("readonly", "");
      input.style.position = "fixed";
      input.style.opacity = "0";
      document.body.appendChild(input);
      input.select();
      try {
        document.execCommand("copy");
        showToast("Download URL copied", "copy");
      } catch (error) {
        console.error(LOG_PREFIX, "Clipboard fallback failed", error);
        window.prompt("Copy the link below:", text);
      } finally {
        input.remove();
      }
      return Promise.resolve();
    }

    function copyStreamUrl() {
      const text = absoluteStreamUrl;
      if (navigator.clipboard && window.isSecureContext) {
        return navigator.clipboard.writeText(text).then(() => showToast("Stream URL copied", "copy"));
      }
      const input = document.createElement("textarea");
      input.value = text;
      input.setAttribute("readonly", "");
      input.style.position = "fixed";
      input.style.opacity = "0";
      document.body.appendChild(input);
      input.select();
      try {
        document.execCommand("copy");
        showToast("Stream URL copied", "copy");
      } catch (error) {
        console.error(LOG_PREFIX, "Clipboard fallback failed", error);
        window.prompt("Copy the link below:", text);
      } finally {
        input.remove();
      }
      return Promise.resolve();
    }

    function buildActions() {
      const actions = [
        {
          text: "Copy Stream",
          desc: "Copy preview address",
          click: copyStreamUrl,
          icon: "link",
        },
        {
          text: "Copy Download",
          desc: "Copy direct download address",
          click: copyDownloadUrl,
          icon: "copy",
        },
      ];

      if (!["video", "audio"].includes(FILE_TYPE)) {
        actions.unshift({
          text: "Open Preview",
          desc: "Open in a new tab",
          url: absoluteStreamUrl,
          icon: "external-link",
        });
      }

      if (FILE_TYPE === "video" || FILE_TYPE === "audio") {
        actions.push(
          {
            text: "VLC Player",
            desc: "Stream to VLC on Android",
            url: `intent:${absoluteStreamUrl}#Intent;action=android.intent.action.VIEW;type=${FILE_TYPE}/*;package=org.videolan.vlc;end`,
            icon: "monitor-play",
          },
          {
            text: "MX Player",
            desc: "Stream to MX Player",
            url: `intent:${absoluteStreamUrl}#Intent;action=android.intent.action.VIEW;type=${FILE_TYPE}/*;package=com.mxtech.videoplayer.ad;end`,
            icon: "play-circle",
          },
          {
            text: "iOS VLC",
            desc: "Open stream in VLC",
            url: `vlc-x-callback://x-callback-url/stream?url=${encodeURIComponent(absoluteStreamUrl)}`,
            icon: "smartphone",
          },
          {
            text: "nPlayer",
            desc: "Open stream in nPlayer",
            url: `nplayer-${absoluteStreamUrl}`,
            icon: "play",
          }
        );
      }

      const container = document.getElementById("action-buttons");
      if (!container) return;
      container.textContent = "";
      actions.forEach((action) => {
        const element = document.createElement(action.click ? "button" : "a");
        element.className = "action-card";
        if (action.click) {
          element.type = "button";
          element.setAttribute("aria-label", action.text);
          element.addEventListener("click", action.click);
        } else {
          element.href = action.url;
        }
        element.innerHTML = `
          <div class="action-icon"><i data-lucide="${action.icon}"></i></div>
          <div>
            <span class="action-text"></span>
            <span class="action-desc"></span>
          </div>
        `;
        element.querySelector(".action-text").textContent = action.text;
        element.querySelector(".action-desc").textContent = action.desc;
        container.appendChild(element);
      });
    }

    buildActions();

    if (FILE_TYPE !== "video") {
      if (window.lucide) window.lucide.createIcons();
      return;
    }

    const shell = document.getElementById("am-player");
    let video = document.getElementById("player");
    if (!shell || !video) return;
    const MERGE = config.merge && Array.isArray(config.merge.parts) ? config.merge : null;
    if (MERGE && MERGE.parts.length > 1 && window.customElements) {
      defineMergedVideo();
      const merged = document.createElement("amaterasu-merged-video");
      merged.id = "player";
      video.replaceWith(merged);
      merged.setParts(MERGE.parts, MERGE.duration, video.poster);
      video = merged;
    }

    const isTouch = window.matchMedia("(pointer: coarse)").matches;
    const playBtn = document.getElementById("play-btn");
    const backwardBtn = document.getElementById("backward-btn");
    const forwardBtn = document.getElementById("forward-btn");
    const muteBtn = document.getElementById("mute-btn");
    const fullscreenBtn = document.getElementById("fullscreen-btn");
    const theaterBtn = document.getElementById("theater-btn");
    const settingsBtn = document.getElementById("settings-btn");
    const audioBtn = document.getElementById("audio-btn");
    const subtitleBtn = document.getElementById("subtitle-btn");
    const progress = document.getElementById("progress");
    const progressFill = document.getElementById("progress-fill");
    const bufferedBar = document.getElementById("buffered-bar");
    const progressThumb = document.getElementById("progress-thumb");
    const progressTooltip = document.getElementById("progress-tooltip");
    const currentTimeEl = document.getElementById("current-time");
    const durationTimeEl = document.getElementById("duration-time");
    const seekIndicator = document.getElementById("seek-indicator");
    const settingsPanel = document.getElementById("settings-panel");
    const audioPanel = document.getElementById("audio-panel");
    const subtitlePanel = document.getElementById("subtitle-panel");
    const audioList = document.getElementById("audio-track-list");
    const subtitleList = document.getElementById("subtitle-track-list");
    const speedGrid = document.getElementById("speed-grid");
    const loopBtn = document.getElementById("loop-btn");
    const pipBtn = document.getElementById("pip-btn");
    const autoplayNextBtn = document.getElementById("autoplay-next-btn");
    const infoResolution = document.getElementById("info-resolution");
    const helpModal = document.getElementById("help-modal");
    const volumeRange = document.getElementById("volume-range");
    const bigPlayBtn = document.getElementById("big-play-btn");
    const helpBtn = document.getElementById("help-btn");
    const helpCloseBtn = document.getElementById("help-close-btn");
    const errorCard = document.getElementById("error-card");
    const errorMessage = document.getElementById("error-message");
    const retryBtn = document.getElementById("retry-btn");
    const errorDownload = document.getElementById("error-download");
    const statsPanel = document.getElementById("stats-panel");
    const gestureLeft = document.getElementById("gesture-left");
    const gestureRight = document.getElementById("gesture-right");
    const subtitleOverlay = document.getElementById("subtitle-overlay");
    const subtitleText = document.getElementById("subtitle-text");
    const subtitleStatus = document.getElementById("subtitle-status");
    const subtitleDelayInput = document.getElementById("subtitle-delay");
    const subtitleDelayValue = document.getElementById("subtitle-delay-value");
    const subtitleStyled = document.getElementById("subtitle-styled");
    const panels = [settingsPanel, audioPanel, subtitlePanel];

    let rafId = 0;
    let idleTimer = 0;
    let draggingProgress = false;
    let pendingProgressTime = null;
    let lastTapTime = 0;
    let touchState = null;
    let brightness = 1;
    let hideGestureTimer = 0;
    let helpPreviousFocus = null;
    let statsVisible = false;
    let hlsInstance = null;
    let trackInfo = { audio: [], subtitle: [] };
    let subtitleCues = [];
    let subtitleCueKey = null;
    let activeSubtitleUrl = "";
    let activeSubtitle = null;
    let subtitleSelectionId = 0;
    let subtitleQueue = Promise.resolve();
    let subtitleDelay = 0;
    let subtitleRequest = null;
    let subtitleFrom = 0; // where the running or finished extraction started
    let subtitleDone = false;
    let remux = null;
    let remuxFailed = false;
    let tracksReady = Promise.resolve();
    const subtitleCache = new Map();
    let decoderStartup = null;
    let audioSelectionId = 0;
    let activeAudioIndex = 0;
    let autoplayNext = Boolean(PLAYLIST && PLAYLIST.next_url);

    function clamp(value, min, max, fallback = min) {
      const numeric = Number(value);
      if (!Number.isFinite(numeric)) return fallback;
      return Math.min(max, Math.max(min, numeric));
    }

    function formatTime(seconds) {
      if (!Number.isFinite(seconds) || seconds < 0) return "0:00";
      const total = Math.floor(seconds);
      const hours = Math.floor(total / 3600);
      const minutes = Math.floor((total % 3600) / 60);
      const secs = total % 60;
      if (hours > 0) {
        return `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
      }
      return `${minutes}:${String(secs).padStart(2, "0")}`;
    }

    function setIcon(button, name) {
      if (!button) return;
      button.innerHTML = `<i data-lucide="${name}"></i>`;
      if (window.lucide) window.lucide.createIcons();
    }

    function closePanels(exceptPanel = null) {
      panels.forEach((panel) => {
        if (panel && panel !== exceptPanel) panel.hidden = true;
      });
      [audioBtn, subtitleBtn, settingsBtn].forEach((button, index) => {
        button.setAttribute("aria-expanded", String(![audioPanel, subtitlePanel, settingsPanel][index].hidden));
      });
    }

    function togglePanel(panel) {
      if (!panel) return;
      const shouldOpen = panel.hidden;
      panel.hidden = !shouldOpen;
      closePanels(panel);
      showControls();
    }

    function setBuffering(active) {
      shell.classList.toggle("is-buffering", active);
    }

    function updatePlayState() {
      const paused = video.paused;
      shell.classList.toggle("is-paused", paused);
      if (playBtn) playBtn.setAttribute("aria-label", paused ? "Play" : "Pause");
      setIcon(playBtn, paused ? "play" : "pause");
      if (paused) setBuffering(false);
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
      updateProgress();
      showControls();
    }

    function updateMuteState() {
      const muted = video.muted || video.volume === 0;
      if (muteBtn) muteBtn.setAttribute("aria-label", muted ? "Unmute" : "Mute");
      setIcon(muteBtn, muted ? "volume-x" : video.volume < 0.5 ? "volume-1" : "volume-2");
      if (volumeRange) volumeRange.value = String(video.muted ? 0 : video.volume);
      try {
        localStorage.setItem("amaterasu_volume", String(video.volume));
        localStorage.setItem("amaterasu_muted", String(video.muted));
      } catch (error) {
        console.warn(LOG_PREFIX, "Could not persist volume", error);
      }
    }

    function seekBy(delta) {
      if (!Number.isFinite(video.duration)) return;
      video.currentTime = clamp(video.currentTime + delta, 0, video.duration);
      const text = delta < 0 ? "-10s" : "+10s";
      seekIndicator.textContent = text;
      seekIndicator.classList.remove("is-visible");
      void seekIndicator.offsetWidth;
      seekIndicator.classList.add("is-visible");
      showControls();
    }

    function togglePlay() {
      if (video.paused) {
        video.play().catch((error) => console.warn(LOG_PREFIX, "Play failed", error));
      } else {
        video.pause();
      }
    }

    function showControls() {
      shell.classList.remove("is-idle");
      window.clearTimeout(idleTimer);
      const delay = isTouch ? 4000 : 3000;
      idleTimer = window.setTimeout(() => {
        if (!video.paused && !draggingProgress && panels.every((panel) => panel.hidden)) shell.classList.add("is-idle");
      }, delay);
    }

    function setProgressFromClientX(clientX, commit = true) {
      if (!progress || !Number.isFinite(video.duration) || video.duration <= 0) return;
      const rect = progress.getBoundingClientRect();
      const pct = clamp((clientX - rect.left) / rect.width, 0, 1);
      const target = pct * video.duration;
      progressFill.style.width = `${pct * 100}%`;
      progressThumb.style.left = `${pct * 100}%`;
      currentTimeEl.textContent = formatTime(target);
      progress.setAttribute("aria-valuenow", String(Math.round(target)));
      progress.setAttribute("aria-valuetext", `${formatTime(target)} of ${formatTime(video.duration)}`);
      if (commit) video.currentTime = target;
      showControls();
      return target;
    }

    function updateBuffered() {
      if (!Number.isFinite(video.duration) || video.duration <= 0 || !video.buffered.length) {
        bufferedBar.style.width = "0%";
        return;
      }
      // Show the range being played, not the furthest one: a seek can leave gaps.
      let bufferedEnd = 0;
      for (let index = 0; index < video.buffered.length; index += 1) {
        if (video.buffered.start(index) <= video.currentTime + 0.5) bufferedEnd = video.buffered.end(index);
      }
      bufferedBar.style.width = `${clamp((bufferedEnd / video.duration) * 100, 0, 100)}%`;
    }

    function updateProgress() {
      const duration = Number.isFinite(video.duration) ? video.duration : 0;
      const current = Number.isFinite(video.currentTime) ? video.currentTime : 0;
      const pct = duration > 0 ? clamp((current / duration) * 100, 0, 100) : 0;
      if (!draggingProgress) {
        progressFill.style.width = `${pct}%`;
        progressThumb.style.left = `${pct}%`;
        currentTimeEl.textContent = formatTime(current);
        progress.setAttribute("aria-valuenow", String(Math.round(current)));
        progress.setAttribute("aria-valuetext", `${formatTime(current)} of ${formatTime(duration)}`);
      }
      durationTimeEl.textContent = formatTime(duration);
      progress.setAttribute("aria-valuemax", String(Math.round(duration)));
      if (statsVisible) updateStats();
      if (!video.paused && !video.ended && !rafId) {
        rafId = window.requestAnimationFrame(() => {
          rafId = 0;
          updateProgress();
        });
      }
    }

    function updateInfo() {
      if (infoResolution) {
        infoResolution.textContent = video.videoWidth && video.videoHeight ? `${video.videoWidth}x${video.videoHeight}` : "Unknown";
      }
    }

    function createRadioOption(name, label, checked, onChange) {
      const option = document.createElement("label");
      option.className = "am-track-option";
      const input = document.createElement("input");
      input.type = "radio";
      input.name = name;
      input.checked = checked;
      input.addEventListener("change", onChange);
      const span = document.createElement("span");
      span.textContent = label;
      option.append(input, span);
      return option;
    }

    function canRemux() {
      return !remuxFailed
        && video.tagName === "VIDEO"
        && Boolean(window.AmaterasuRemuxStream?.supports(trackInfo.video?.mse));
    }

    function playbackState() {
      return {
        currentTime: Number(video.currentTime) || 0,
        autoplay: !video.paused,
        volume: video.volume,
        muted: video.muted,
        playbackRate: video.playbackRate,
        loop: video.loop,
      };
    }

    // The server's remuxed stream keeps the browser's own decoder. The JavaScript
    // decoder is slower, so it is only for codecs and styling browsers cannot do.
    async function activateAdvancedDecoder(audioIndex, label, styled = false) {
      if (!decoderStartup && video.tagName === "VIDEO") {
        const index = Number.isInteger(audioIndex) ? audioIndex : activeAudioIndex;
        decoderStartup = (async () => {
          const state = playbackState();
          if (!styled) await tracksReady;
          if (!styled && canRemux()) {
            try {
              await startRemux(index, state);
              return;
            } catch (error) {
              console.warn(LOG_PREFIX, "Converted stream failed; trying the advanced decoder", error);
              remuxFailed = true;
            }
          }
          await startAdvancedDecoder(state);
        })().finally(() => { decoderStartup = null; });
      }
      if (decoderStartup) await decoderStartup;
      video.setSubtitleDelay?.(subtitleDelay);
      if (Number.isInteger(audioIndex)) {
        await video.selectAudioByIndex?.(audioIndex);
        activeAudioIndex = audioIndex;
        buildAudioTracks();
        if (label) showToast(`Audio: ${label}`, "languages");
      }
      return video;
    }

    async function startRemux(audioIndex, state) {
      const media = video;
      shell.setAttribute("aria-busy", "true");
      remux ||= new window.AmaterasuRemuxStream(media, {
        url: REMUX_URL,
        type: trackInfo.video.mse,
        duration: trackInfo.duration || media.duration || 0,
      });
      try {
        const opening = remux.media ? remux.selectAudio(audioIndex) : remux.open(audioIndex, state.currentTime);
        media.playbackRate = state.playbackRate;
        // Asking right away keeps the viewer's click valid as permission to play.
        if (state.autoplay) media.play().catch(() => undefined);
        await opening;
        activeAudioIndex = audioIndex;
        errorCard.hidden = true;
      } catch (error) {
        stopRemux();
        throw error;
      } finally {
        shell.setAttribute("aria-busy", "false");
        updatePlayState();
      }
    }

    function stopRemux() {
      remux?.destroy();
      remux = null;
    }

    async function startAdvancedDecoder(state) {
      if (!window.AmaterasuLibmediaPlayer) {
        throw new Error("Advanced decoder is unavailable");
      }

      stopRemux();
      const previous = video;
      previous.pause();
      if (hlsInstance) {
        hlsInstance.destroy();
        hlsInstance = null;
      }

      const advanced = document.createElement("amaterasu-libmedia-player");
      advanced.id = "player";
      advanced.addEventListener("advancedstreams", (event) => {
        if (video !== advanced) return;
        const audio = (event.detail || [])
          .filter((stream) => stream && [1, "Audio"].includes(stream.mediaType))
          .map((stream, index) => {
            const metadata = stream.metadata || {};
            return {
              index,
              title: [metadata.title, metadata.language].filter(Boolean).join(" · ") || `Track ${index + 1}`,
            };
          });
        if (audio.length > 1 && (!Array.isArray(trackInfo.audio) || trackInfo.audio.length <= 1)) {
          trackInfo.audio = audio;
          buildAudioTracks();
        }
        if (!trackInfo.subtitle.length) {
          trackInfo.subtitle = (event.detail || [])
            .filter((stream) => stream && [3, "Subtitle"].includes(stream.mediaType))
            .map((stream, index) => ({
              index,
              title: [stream.metadata?.title, stream.metadata?.language].filter(Boolean).join(" · ") || `Subtitle ${index + 1}`,
              url: TRACKS_URL ? `${TRACKS_URL.replace("/api/tracks/", "/subs/")}/${index}.vtt` : `embedded:${index}`,
            }));
          buildSubtitleTracks();
        }
      });
      previous.replaceWith(advanced);
      video = advanced;
      bindMediaEvents(video);
      video.loop = state.loop;
      video.style.filter = previous.style.filter;
      shell.setAttribute("aria-busy", "true");
      try {
        await advanced.open(absoluteStreamUrl, {
          audioIndex: activeAudioIndex,
          currentTime: state.currentTime,
          autoplay: state.autoplay,
          volume: state.volume,
          muted: state.muted,
          playbackRate: state.playbackRate,
        });
        errorCard.hidden = true;
        buildAudioTracks();
        updateInfo();
      } catch (error) {
        console.error(LOG_PREFIX, "Advanced decoder failed", error);
        advanced.replaceWith(previous);
        video = previous;
        await loadHlsIfNeeded();
        previous.currentTime = state.currentTime;
        previous.playbackRate = state.playbackRate;
        if (state.autoplay) previous.play().catch(() => undefined);
        showToast("Advanced decoder could not play this file", "triangle-alert", 4200);
        throw error;
      } finally {
        shell.setAttribute("aria-busy", "false");
        updatePlayState();
      }
    }

    async function switchAudioTrack(index, label) {
      const selectionId = ++audioSelectionId;
      audioList.setAttribute("aria-busy", "true");
      try {
        if (decoderStartup) await decoderStartup;
        if (selectionId !== audioSelectionId) return;
        const nativeTracks = video.audioTracks;
        if (!remux && nativeTracks && nativeTracks.length > index) {
          Array.from(nativeTracks).forEach((track, candidateIndex) => {
            track.enabled = candidateIndex === index;
          });
          activeAudioIndex = index;
          buildAudioTracks();
          showToast(`Audio: ${label}`, "languages");
          return;
        }

        if (typeof video.selectAudioByIndex === "function") {
          await video.selectAudioByIndex(index);
          if (selectionId !== audioSelectionId) return;
          activeAudioIndex = index;
          buildAudioTracks();
          showToast(`Audio: ${label}`, "languages");
          return;
        }

        await activateAdvancedDecoder(index, label);
      } catch (error) {
        if (selectionId === audioSelectionId) {
          console.warn(LOG_PREFIX, "Audio selection failed", error);
          showToast("Could not switch audio. Try this track again.", "triangle-alert", 4200);
        }
      } finally {
        if (selectionId === audioSelectionId) {
          audioList.setAttribute("aria-busy", "false");
          buildAudioTracks();
        }
      }
    }

    function buildAudioTracks() {
      const nativeTracks = video.audioTracks ? Array.from(video.audioTracks) : [];
      const discovered = Array.isArray(trackInfo.audio) ? trackInfo.audio : [];
      const tracks = discovered.length > 1
        ? discovered
        : nativeTracks.map((track, index) => ({
          index,
          title: track.label || track.language || `Track ${index + 1}`,
        }));
      if (tracks.length <= 1) {
        audioBtn.hidden = true;
        audioList.innerHTML = "";
        return;
      }
      audioBtn.hidden = false;
      audioList.innerHTML = "";
      tracks.forEach((track, index) => {
        const label = track.title || `Track ${index + 1}`;
        audioList.appendChild(createRadioOption("audio-track", label, index === activeAudioIndex, () => {
          switchAudioTrack(index, label).catch(() => undefined);
        }));
      });
    }

    /** Switch engines when the browser would play this file silent or without a picture. */
    function checkPlayable() {
      if (decoderStartup || remux || video.tagName !== "VIDEO" || video.readyState < 1 || !trackInfo.video) return;
      const codec = trackInfo.audio[0]?.codec;
      const silent = codec && !NATIVE_AUDIO.test(codec)
        && !({ ac3: "ac-3", eac3: "ec-3" }[codec] && video.canPlayType(`audio/mp4; codecs="${{ ac3: "ac-3", eac3: "ec-3" }[codec]}"`));
      const blank = video.videoWidth === 0;
      if (!silent && !blank) return;
      activateAdvancedDecoder().catch((error) => {
        console.warn(LOG_PREFIX, "Could not switch playback engine", error);
        if (blank) showError();
      });
    }

    function parseSubtitleTimestamp(value) {
      const parts = String(value).trim().replace(",", ".").split(":");
      let seconds = 0;
      parts.forEach((part) => {
        seconds = seconds * 60 + Number(part);
      });
      return Number.isFinite(seconds) ? seconds : 0;
    }

    function parseWebVtt(text) {
      const lines = String(text).replace(/\r/g, "").split("\n");
      const cues = [];
      for (let index = 0; index < lines.length; index += 1) {
        if (!lines[index].includes("-->")) continue;
        const timing = lines[index].split("-->");
        const start = parseSubtitleTimestamp(timing[0]);
        const end = parseSubtitleTimestamp(timing[1].trim().split(/\s+/)[0]);
        const content = [];
        index += 1;
        while (index < lines.length && lines[index].trim()) {
          content.push(lines[index]);
          index += 1;
        }
        if (end > start) {
          cues.push({
            start,
            end,
            text: content.join("\n")
              .replace(/<br\s*\/?>/gi, "\n")
              .replace(/<[^>]*>/g, ""),
          });
        }
      }
      return cues.sort((left, right) => left.start - right.start);
    }

    function paintSubtitle() {
      const current = (Number(video.currentTime) || 0) - subtitleDelay;
      const active = subtitleCues.filter((cue) => current >= cue.start && current < cue.end);
      const key = active.map((cue) => `${cue.start}:${cue.end}:${cue.text}`).join("|");
      if (key === subtitleCueKey) return;
      subtitleCueKey = key;
      subtitleOverlay.hidden = active.length === 0;
      subtitleText.textContent = active.map((cue) => cue.text).join("\n");
    }

    function selectSubtitle(subtitle, label) {
      const selectionId = ++subtitleSelectionId;
      subtitleRequest?.abort();
      activeSubtitleUrl = subtitle ? subtitle.url : "";
      activeSubtitle = subtitle;
      subtitleCues = [];
      subtitleCueKey = null;
      paintSubtitle();
      subtitleList.setAttribute("aria-busy", "true");
      if (subtitleStatus) subtitleStatus.textContent = subtitle ? `Loading ${label}…` : "";
      subtitleQueue = subtitleQueue.catch(() => undefined).then(async () => {
        if (selectionId !== subtitleSelectionId) return;
        if (decoderStartup) await decoderStartup;
        if (selectionId !== subtitleSelectionId) return;
        if (!subtitle) {
          if (typeof video.setSubtitleEnabled === "function") {
            await video.setSubtitleEnabled(false);
          }
          showToast("Subtitles off", "captions");
          return;
        }

        if (subtitle.embedded && subtitleStyled?.checked && window.AmaterasuLibmediaPlayer) {
          try {
            if (typeof video.selectSubtitleByIndex === "function") {
              await video.selectSubtitleByIndex(subtitle.index);
            } else {
              await activateAdvancedDecoder(activeAudioIndex, "", true);
              if (selectionId !== subtitleSelectionId) return;
              await video.selectSubtitleByIndex(subtitle.index);
            }
            if (selectionId !== subtitleSelectionId) return;
            if (subtitleStatus) subtitleStatus.textContent = label;
            showToast(`Subtitles: ${label}`, "captions");
            return;
          } catch (error) {
            if (selectionId !== subtitleSelectionId) return;
            console.warn(LOG_PREFIX, "Advanced subtitles unavailable; using WebVTT fallback", error);
          }
        }

        if (typeof video.setSubtitleEnabled === "function") {
          await video.setSubtitleEnabled(false);
        }
        if (selectionId !== subtitleSelectionId) return;
        if (!subtitle.url || subtitle.url.startsWith("embedded:")) throw new Error("No subtitle fallback is available");
        const at = Number(video.currentTime) || 0;
        await loadSubtitleCues(subtitle, selectionId, subtitle.embedded && at > 30 ? at - 15 : 0);
        if (selectionId !== subtitleSelectionId || activeSubtitleUrl !== subtitle.url) return;
        showToast(`Subtitles: ${label}`, "captions");
        if (subtitleStatus) subtitleStatus.textContent = label;
      }).catch((error) => failSubtitle(error, selectionId)).finally(() => {
        if (selectionId === subtitleSelectionId) {
          subtitleList.setAttribute("aria-busy", "false");
          buildSubtitleTracks();
        }
      });
      return subtitleQueue;
    }

    async function failSubtitle(error, selectionId) {
      if (selectionId !== subtitleSelectionId || error.name === "AbortError") return;
      activeSubtitleUrl = "";
      activeSubtitle = null;
      if (subtitleStatus) subtitleStatus.textContent = "Could not load this track. Select it to retry.";
      await video.setSubtitleEnabled?.(false);
      console.warn(LOG_PREFIX, "Subtitle load failed", error);
      showToast("Could not load this subtitle track. Select it to retry.", "triangle-alert", 4200);
      buildSubtitleTracks();
    }

    /** Resolves once the server answers; cues keep arriving and appear as they do. */
    async function loadSubtitleCues(subtitle, selectionId, from) {
      subtitleRequest?.abort();
      const request = subtitleRequest = new AbortController();
      const cached = subtitleCache.get(subtitle.url);
      subtitleCues = cached || [];
      subtitleFrom = cached ? 0 : from;
      subtitleDone = Boolean(cached);
      subtitleCueKey = null;
      paintSubtitle();
      if (cached) return;
      const cues = subtitleCues;
      const response = await fetch(from > 0 ? `${subtitle.url}?t=${from.toFixed(2)}` : subtitle.url, { signal: request.signal });
      if (!response.ok) throw new Error(`Subtitle request failed: ${response.status}`);
      const read = async () => {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let text = "";
        for (;;) {
          const { done, value } = await reader.read();
          if (request.signal.aborted) return;
          text += done ? decoder.decode() : decoder.decode(value, { stream: true }).replace(/\r/g, "");
          const cut = done ? text.length : text.lastIndexOf("\n\n") + 1; // whole cues only
          if (cut > 0) {
            for (const cue of parseWebVtt(text.slice(0, cut))) cues.push(cue);
            text = text.slice(cut);
            paintSubtitle();
          }
          if (done) break;
        }
        subtitleDone = true;
        if (from > 0) return;
        if (!cues.length) throw new Error("This subtitle track contains no readable cues");
        if (subtitleCache.size >= 4) subtitleCache.delete(subtitleCache.keys().next().value);
        subtitleCache.set(subtitle.url, cues);
      };
      read().catch((error) => { if (!request.signal.aborted) failSubtitle(error, selectionId); });
    }

    /** After a seek, restart extraction when the running one is nowhere near. */
    function followSubtitle() {
      if (!activeSubtitle?.embedded || !subtitleRequest || (subtitleStyled?.checked && video.selectSubtitleByIndex)) return;
      const at = Number(video.currentTime) || 0;
      const reached = subtitleCues.length ? subtitleCues[subtitleCues.length - 1].end : subtitleFrom;
      if (at >= subtitleFrom && (subtitleDone || at <= reached + 120)) return;
      const selectionId = subtitleSelectionId;
      loadSubtitleCues(activeSubtitle, selectionId, at > 30 ? at - 15 : 0)
        .catch((error) => failSubtitle(error, selectionId));
    }

    function buildSubtitleTracks() {
      const embedded = Array.isArray(trackInfo.subtitle)
        ? trackInfo.subtitle.map((subtitle) => ({ ...subtitle, embedded: true }))
        : [];
      document.getElementById("subtitle-compatibility").hidden = !embedded.some((track) => /^(ass|ssa)$/.test(track.codec || ""));
      const tracks = [
        ...SUBTITLES.map((subtitle, index) => ({
          ...subtitle,
          title: subtitle.label || `Subtitle ${index + 1}`,
        })),
        ...embedded,
      ];
      if (!tracks.length) {
        subtitleBtn.hidden = true;
        subtitleList.innerHTML = "";
        return;
      }
      subtitleBtn.hidden = false;
      subtitleList.innerHTML = "";
      subtitleList.appendChild(createRadioOption("subtitle-track", "Off", !activeSubtitleUrl, () => {
        selectSubtitle(null, "Off").catch(() => undefined);
      }));
      tracks.forEach((track, index) => {
        const label = track.title || track.label || `Subtitle ${index + 1}`;
        subtitleList.appendChild(createRadioOption("subtitle-track", label, track.url === activeSubtitleUrl, () => {
          selectSubtitle(track, label).catch((error) => {
            console.warn(LOG_PREFIX, "Subtitle load failed", error);
            showToast("Could not load this subtitle track", "triangle-alert", 4200);
          });
        }));
      });
    }

    /** Swap Telegram's small thumbnail for the file's own cover once it is ready. */
    function showHdPoster(url) {
      const image = new Image();
      image.onload = () => { if (video.tagName === "VIDEO") video.poster = url; };
      image.src = url;
    }

    async function loadTrackInfo() {
      if (!TRACKS_URL) {
        buildAudioTracks();
        buildSubtitleTracks();
        return;
      }
      try {
        const response = await fetch(TRACKS_URL);
        if (response.ok) {
          const discovered = await response.json();
          trackInfo.video = discovered?.video || null;
          trackInfo.duration = Number(discovered?.duration) || 0;
          if (Number.isInteger(discovered?.cover) && video.poster) showHdPoster(`${video.poster}?hd=1`);
          for (const kind of ["audio", "subtitle"]) {
            if (Array.isArray(discovered?.[kind]) && discovered[kind].length) trackInfo[kind] = discovered[kind];
          }
        }
      } catch (error) {
        console.warn(LOG_PREFIX, "Track discovery failed", error);
      }
      buildAudioTracks();
      buildSubtitleTracks();
      if (
        Array.isArray(trackInfo.audio)
        && trackInfo.audio.length > 1
        && !canRemux()
        && window.AmaterasuLibmediaPlayer
      ) {
        window.AmaterasuLibmediaPlayer.preload();
      }
    }

    function buildSpeeds() {
      const speeds = [0.25, 0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
      speedGrid.innerHTML = "";
      speeds.forEach((speed) => {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "am-chip";
        chip.textContent = `${speed}x`;
        chip.setAttribute("aria-label", `Set speed to ${speed}x`);
        chip.addEventListener("click", () => {
          video.playbackRate = speed;
          try {
            localStorage.setItem("amaterasu_rate", String(speed));
          } catch (error) {
            console.warn(LOG_PREFIX, "Could not persist playback rate", error);
          }
          Array.from(speedGrid.children).forEach((child) => child.classList.toggle("is-active", child === chip));
          showToast(`Speed ${speed}x`, "gauge");
        });
        speedGrid.appendChild(chip);
      });
    }

    async function toggleFullscreen() {
      try {
        const fsElement = document.fullscreenElement
          || document.webkitFullscreenElement
          || document.mozFullScreenElement
          || document.msFullscreenElement;

        if (fsElement) {
          if (document.exitFullscreen) {
            await document.exitFullscreen();
          } else if (document.webkitExitFullscreen) {
            document.webkitExitFullscreen();
          } else if (document.mozCancelFullScreen) {
            document.mozCancelFullScreen();
          } else if (document.msExitFullscreen) {
            document.msExitFullscreen();
          }
          return;
        }

        if (shell.requestFullscreen) {
          await shell.requestFullscreen();
        } else if (shell.webkitRequestFullscreen) {
          shell.webkitRequestFullscreen();
        } else if (shell.mozRequestFullScreen) {
          shell.mozRequestFullScreen();
        } else if (shell.msRequestFullscreen) {
          shell.msRequestFullscreen();
        } else if (video.webkitEnterFullscreen) {
          video.webkitEnterFullscreen();
        } else if (video.webkitSupportsFullscreen) {
          video.webkitEnterFullscreen();
        } else {
          showToast("Fullscreen is not supported on this device", "info");
        }
      } catch (error) {
        console.warn(LOG_PREFIX, "Fullscreen failed", error);
        if (video.webkitEnterFullscreen) {
          try {
            video.webkitEnterFullscreen();
          } catch (fallbackError) {
            console.warn(LOG_PREFIX, "Fallback fullscreen also failed", fallbackError);
            showToast("Fullscreen is not available", "triangle-alert");
          }
        }
      }
    }

    function updateFullscreenIcon() {
      const fsElement = document.fullscreenElement
        || document.webkitFullscreenElement
        || document.mozFullScreenElement
        || document.msFullscreenElement;
      setIcon(fullscreenBtn, fsElement ? "minimize" : "maximize");
    }

    async function togglePip() {
      try {
        if (document.pictureInPictureElement) {
          await document.exitPictureInPicture();
        } else if (document.pictureInPictureEnabled && video.requestPictureInPicture) {
          await video.requestPictureInPicture();
        } else if (video.webkitSupportsPresentationMode && video.webkitSetPresentationMode) {
          const mode = video.webkitPresentationMode === "picture-in-picture" ? "inline" : "picture-in-picture";
          video.webkitSetPresentationMode(mode);
        } else {
          showToast("Picture in Picture is not available here", "info");
        }
      } catch (error) {
        console.warn(LOG_PREFIX, "Picture in Picture failed", error);
        showToast("Picture in Picture failed", "triangle-alert");
      }
    }

    function updateLoopButton() {
      loopBtn.textContent = video.loop ? "On" : "Off";
      loopBtn.setAttribute("aria-pressed", String(video.loop));
    }

    function setGestureIndicator(side, value) {
      const element = side === "left" ? gestureLeft : gestureRight;
      const fill = element.querySelector(".am-gesture-fill");
      fill.style.height = `${clamp(value * 100, 0, 100)}%`;
      element.classList.add("is-visible");
      window.clearTimeout(hideGestureTimer);
      hideGestureTimer = window.setTimeout(() => {
        gestureLeft.classList.remove("is-visible");
        gestureRight.classList.remove("is-visible");
      }, 1500);
    }

    function addRipple(clientX, clientY) {
      const rect = shell.getBoundingClientRect();
      const ripple = document.createElement("span");
      ripple.className = "am-ripple";
      ripple.style.left = `${clientX - rect.left}px`;
      ripple.style.top = `${clientY - rect.top}px`;
      shell.appendChild(ripple);
      ripple.addEventListener("animationend", () => ripple.remove(), { once: true });
    }

    function toggleHelp(open) {
      helpModal.hidden = !open;
      if (open) {
        helpPreviousFocus = document.activeElement;
        helpCloseBtn.focus();
      } else if (helpPreviousFocus && helpPreviousFocus.focus) {
        helpPreviousFocus.focus();
      }
    }

    function trapHelpFocus(event) {
      if (helpModal.hidden || event.key !== "Tab") return;
      const focusable = Array.from(helpModal.querySelectorAll("button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])"));
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        last.focus();
        event.preventDefault();
      } else if (!event.shiftKey && document.activeElement === last) {
        first.focus();
        event.preventDefault();
      }
    }

    function readyStateLabel() {
      return ["HAVE_NOTHING", "HAVE_METADATA", "HAVE_CURRENT_DATA", "HAVE_FUTURE_DATA", "HAVE_ENOUGH_DATA"][video.readyState] || "UNKNOWN";
    }

    function updateStats() {
      let dropped = "n/a";
      let total = "n/a";
      if (video.getVideoPlaybackQuality) {
        const quality = video.getVideoPlaybackQuality();
        dropped = quality.droppedVideoFrames;
        total = quality.totalVideoFrames;
      }
      let ahead = null;
      for (let index = 0; index < video.buffered.length; index += 1) {
        if (video.buffered.start(index) <= video.currentTime && video.buffered.end(index) >= video.currentTime) {
          ahead = video.buffered.end(index) - video.currentTime;
          break;
        }
      }
      statsPanel.textContent = `Buffered ahead: ${ahead === null ? "Unavailable" : `${ahead.toFixed(1)}s`}\nDropped frames: ${dropped}/${total}\nReady state: ${readyStateLabel()}`;
    }

    function toggleStats() {
      statsVisible = !statsVisible;
      statsPanel.hidden = !statsVisible;
      if (statsVisible) updateStats();
    }

    function showError() {
      const code = video.error ? video.error.code : "unknown";
      errorMessage.textContent = video.error?.message || `Playback stopped (error ${code}). Retry or open the stream in an external player.`;
      errorDownload.href = absoluteDownloadUrl;
      errorCard.hidden = false;
      showToast("Playback error", "triangle-alert");
    }

    function loadHlsIfNeeded() {
      const isHls = /mpegurl|x-mpegurl|vnd\.apple\.mpegurl/i.test(MIME_TYPE) || /\.m3u8($|\?)/i.test(absoluteStreamUrl);
      if (!isHls) return Promise.resolve();
      if (video.canPlayType("application/vnd.apple.mpegurl")) {
        video.src = absoluteStreamUrl;
        return Promise.resolve();
      }
      return new Promise((resolve, reject) => {
        if (window.Hls) {
          resolve();
          return;
        }
        const script = document.createElement("script");
        script.src = "https://cdn.jsdelivr.net/npm/hls.js@latest";
        script.onload = resolve;
        script.onerror = reject;
        document.head.appendChild(script);
      }).then(() => {
        if (window.Hls && window.Hls.isSupported()) {
          hlsInstance = new window.Hls();
          hlsInstance.loadSource(absoluteStreamUrl);
          hlsInstance.attachMedia(video);
        } else {
          showToast("HLS playback is not supported in this browser.", "info", 4200);
        }
      }).catch((error) => console.warn(LOG_PREFIX, "HLS setup failed", error));
    }

    function applyStoredPrefs() {
      try {
        const storedVolume = localStorage.getItem("amaterasu_volume");
        const storedMuted = localStorage.getItem("amaterasu_muted");
        const storedRate = localStorage.getItem("amaterasu_rate");
        const storedLoop = localStorage.getItem("amaterasu_loop");
        if (storedVolume !== null) video.volume = clamp(storedVolume, 0, 1, video.volume);
        if (storedMuted !== null) video.muted = storedMuted === "true";
        if (storedRate !== null) video.playbackRate = clamp(storedRate, 0.25, 2, 1);
        if (storedLoop !== null) video.loop = storedLoop === "true";
        if (sessionStorage.getItem("amaterasu_theater") === "true") {
          document.body.classList.add("theater-mode");
        }
      } catch (error) {
        console.warn(LOG_PREFIX, "Could not load player preferences", error);
      }
      updateLoopButton();
      updateMuteState();
    }

    function handleMediaError(target) {
      if (target !== video || decoderStartup) return;
      // 3: decoding failed, 4: format not supported. A rejected <source> leaves no error, only networkState 3.
      if (target.tagName === "VIDEO" && ([3, 4].includes(target.error?.code) || target.networkState === 3)) {
        if (remux) remuxFailed = true;
        activateAdvancedDecoder().catch(showError);
        return;
      }
      showError();
    }

    function bindMediaEvents(target) {
      target.addEventListener("play", updatePlayState);
      target.addEventListener("pause", updatePlayState);
      target.addEventListener("volumechange", updateMuteState);
      target.addEventListener("progress", updateBuffered);
      ["waiting", "seeking"].forEach((type) => target.addEventListener(type, () => {
        if (target === video && !target.paused) setBuffering(true);
      }));
      ["playing", "canplay", "seeked", "error"].forEach((type) => target.addEventListener(type, () => {
        if (target === video) setBuffering(false);
      }));
      target.addEventListener("playing", () => { if (target === video) errorCard.hidden = true; });
      target.addEventListener("timeupdate", () => {
        if (target !== video) return;
        updateProgress();
        paintSubtitle();
      });
      target.addEventListener("seeked", () => {
        updateProgress();
        updateBuffered();
        paintSubtitle();
        if (target === video) followSubtitle();
      });
      target.addEventListener("loadedmetadata", () => {
        updateInfo();
        checkPlayable();
        buildAudioTracks();
        buildSubtitleTracks();
        showControls();
      });
      target.addEventListener("error", () => handleMediaError(target));
      target.addEventListener("ended", () => {
        if (target !== video) return;
        if (autoplayNext && PLAYLIST && PLAYLIST.next_url && !target.loop) {
          window.location.assign(PLAYLIST.next_url);
        }
      });
    }

    playBtn.addEventListener("click", togglePlay);
    backwardBtn.addEventListener("click", () => seekBy(-10));
    forwardBtn.addEventListener("click", () => seekBy(10));
    muteBtn.addEventListener("click", () => {
      video.muted = !video.muted;
      updateMuteState();
      showToast(video.muted ? "Muted" : "Unmuted", video.muted ? "volume-x" : "volume-2");
    });
    volumeRange?.addEventListener("input", () => {
      video.volume = Number(volumeRange.value);
      video.muted = video.volume === 0;
      updateMuteState();
    });
    bigPlayBtn?.addEventListener("click", togglePlay);
    fullscreenBtn.addEventListener("click", () => toggleFullscreen().catch((error) => console.warn(LOG_PREFIX, "Fullscreen failed", error)));
    function toggleTheater() {
      const on = document.body.classList.toggle("theater-mode");
      theaterBtn.setAttribute("aria-pressed", String(on));
      try {
        sessionStorage.setItem("amaterasu_theater", String(on));
      } catch (error) {
        console.warn(LOG_PREFIX, "Could not persist theater mode", error);
      }
      showToast(on ? "Theater mode on. Press Esc to leave." : "Theater mode off", "rectangle-horizontal");
    }
    theaterBtn.addEventListener("click", toggleTheater);
    settingsBtn.addEventListener("click", () => togglePanel(settingsPanel));
    audioBtn.addEventListener("click", () => togglePanel(audioPanel));
    subtitleBtn.addEventListener("click", () => togglePanel(subtitlePanel));
    shell.querySelectorAll("[data-panel-close]").forEach((button) => {
      button.addEventListener("click", () => {
        const panel = button.closest(".am-panel");
        closePanels();
        ({ "audio-panel": audioBtn, "subtitle-panel": subtitleBtn, "settings-panel": settingsBtn })[panel.id]?.focus();
      });
    });
    subtitleDelayInput?.addEventListener("input", () => {
      subtitleDelay = clamp(subtitleDelayInput.value, -5, 5);
      subtitleDelayValue.textContent = `${subtitleDelay > 0 ? "+" : ""}${subtitleDelay.toFixed(2)}s`;
      video.setSubtitleDelay?.(subtitleDelay);
      paintSubtitle();
    });
    subtitleStyled?.addEventListener("change", () => {
      if (activeSubtitle?.embedded) {
        selectSubtitle(activeSubtitle, activeSubtitle.title || activeSubtitle.label || "Subtitles").catch(() => undefined);
      }
    });
    pipBtn.addEventListener("click", togglePip);
    loopBtn.addEventListener("click", () => {
      video.loop = !video.loop;
      try {
        localStorage.setItem("amaterasu_loop", String(video.loop));
      } catch (error) {
        console.warn(LOG_PREFIX, "Could not persist loop", error);
      }
      updateLoopButton();
      showToast(video.loop ? "Loop on" : "Loop off", "repeat");
    });
    if (PLAYLIST && PLAYLIST.next_url) {
      autoplayNextBtn.textContent = "On";
      autoplayNextBtn.setAttribute("aria-pressed", "true");
      autoplayNextBtn.addEventListener("click", () => {
        autoplayNext = !autoplayNext;
        autoplayNextBtn.textContent = autoplayNext ? "On" : "Off";
        autoplayNextBtn.setAttribute("aria-pressed", String(autoplayNext));
        showToast(`Autoplay next ${autoplayNext ? "on" : "off"}`, "list-video");
      });
    } else {
      autoplayNextBtn.closest(".am-panel-row").hidden = true;
    }
    if (!document.pictureInPictureEnabled && !video.webkitSupportsPresentationMode) {
      pipBtn.closest(".am-panel-row").hidden = true;
    }
    helpBtn.addEventListener("click", () => toggleHelp(true));
    helpCloseBtn.addEventListener("click", () => toggleHelp(false));
    helpModal.addEventListener("click", (event) => {
      if (event.target === helpModal) toggleHelp(false);
    });
    retryBtn.addEventListener("click", async () => {
      errorCard.hidden = true;
      retryBtn.disabled = true;
      try {
        if (decoderStartup) await decoderStartup;
        if (remux) {
          // Its media source is spent after an error; open a new one at the same place.
          const state = { ...playbackState(), autoplay: true };
          stopRemux();
          await startRemux(activeAudioIndex, state);
        } else {
          await video.load();
        }
        await video.play();
      } catch (error) {
        console.warn(LOG_PREFIX, "Retry play failed", error);
        showError();
      } finally {
        retryBtn.disabled = false;
      }
    });

    progress.addEventListener("pointerdown", (event) => {
      if (event.isPrimary === false || event.button !== 0) return;
      draggingProgress = true;
      progress.setPointerCapture(event.pointerId);
      pendingProgressTime = setProgressFromClientX(event.clientX, false);
    });
    progress.addEventListener("pointermove", (event) => {
      const rect = progress.getBoundingClientRect();
      const pct = clamp((event.clientX - rect.left) / rect.width, 0, 1);
      const preview = pct * (Number.isFinite(video.duration) ? video.duration : 0);
      progressTooltip.textContent = formatTime(preview);
      const edge = progressTooltip.offsetWidth / 2;
      progressTooltip.style.left = `${clamp(pct * rect.width, edge, rect.width - edge)}px`;
      if (draggingProgress) pendingProgressTime = setProgressFromClientX(event.clientX, false);
    });
    progress.addEventListener("pointerup", (event) => {
      if (draggingProgress) {
        pendingProgressTime = setProgressFromClientX(event.clientX, false);
      }
      draggingProgress = false;
      if (Number.isFinite(pendingProgressTime)) video.currentTime = pendingProgressTime;
      pendingProgressTime = null;
      updateProgress();
      if (progress.hasPointerCapture(event.pointerId)) {
        progress.releasePointerCapture(event.pointerId);
      }
    });
    progress.addEventListener("pointercancel", () => {
      pendingProgressTime = null;
      draggingProgress = false;
      updateProgress();
    });
    progress.addEventListener("keydown", (event) => {
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        seekBy(-10);
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        seekBy(10);
      } else if (event.key === "Home" || event.key === "End") {
        event.preventDefault();
        if (Number.isFinite(video.duration)) video.currentTime = event.key === "Home" ? 0 : video.duration;
      }
    });

    shell.addEventListener("mousemove", showControls);
    shell.addEventListener("mouseleave", () => {
      if (!video.paused && !draggingProgress) {
        window.clearTimeout(idleTimer);
        idleTimer = window.setTimeout(() => {
          shell.classList.add("is-idle");
        }, 600);
      }
    });
    shell.addEventListener("click", (event) => {
      if (event.target === video || event.target.id === "tap-layer") {
        if (panels.some((panel) => !panel.hidden)) {
          closePanels();
          return;
        }
        if (!isTouch) {
          togglePlay();
          showControls();
        }
      }
    });
    shell.addEventListener("dblclick", (event) => {
      if (isTouch || (event.target !== video && event.target.id !== "tap-layer")) return;
      toggleFullscreen().catch((error) => console.warn(LOG_PREFIX, "Fullscreen failed", error));
    });
    shell.addEventListener("touchstart", (event) => {
      if (event.touches.length !== 1 || event.target.closest("button, a, input, .am-controls, .am-panel, .am-topbar")) {
        touchState = null;
        return;
      }
      const touch = event.touches[0];
      const shellRect = shell.getBoundingClientRect();
      touchState = {
        startX: touch.clientX,
        startY: touch.clientY,
        lastY: touch.clientY,
        side: touch.clientX < shellRect.left + shellRect.width / 2 ? "left" : "right",
        swiping: false,
        // Inline, a vertical swipe must keep scrolling the page.
        gestures: Boolean(document.fullscreenElement || document.webkitFullscreenElement)
          || document.body.classList.contains("theater-mode"),
        moved: false,
        startVolume: video.volume,
        startBrightness: brightness,
      };
    }, { passive: true });
    shell.addEventListener("touchmove", (event) => {
      if (!touchState || event.touches.length !== 1) return;
      const touch = event.touches[0];
      const dx = touch.clientX - touchState.startX;
      const dy = touch.clientY - touchState.startY;
      if (!touchState.gestures) {
        if (Math.hypot(dx, dy) > 12) touchState.moved = true;
        return;
      }
      if (!touchState.swiping && Math.abs(dy) > 12 && Math.abs(dy) > Math.abs(dx) * 1.2) {
        touchState.swiping = true;
      }
      if (touchState.swiping) {
        event.preventDefault();
        touchState.moved = true;
        const delta = (touchState.startY - touch.clientY) * 0.0025;
        if (touchState.side === "left") {
          brightness = clamp(touchState.startBrightness + delta, 0.2, 2);
          video.style.filter = `brightness(${brightness})`;
          setGestureIndicator("left", (brightness - 0.2) / 1.8);
        } else {
          video.volume = clamp(touchState.startVolume + delta, 0, 1);
          video.muted = video.volume === 0;
          updateMuteState();
          setGestureIndicator("right", video.volume);
        }
      }
    }, { passive: false });
    shell.addEventListener("touchend", (event) => {
      const touch = event.changedTouches[0];
      if (!touchState || touchState.moved) {
        touchState = null;
        return;
      }
      const now = Date.now();
      if (now - lastTapTime <= 300) {
        const rect = shell.getBoundingClientRect();
        const x = touch.clientX - rect.left;
        addRipple(touch.clientX, touch.clientY);
        if (x < rect.width * 0.3) {
          seekBy(-10);
        } else if (x > rect.width * 0.7) {
          seekBy(10);
        } else {
          togglePlay();
        }
        lastTapTime = 0;
      } else {
        lastTapTime = now;
        if (shell.classList.contains("is-idle")) {
          showControls();
        } else if (!video.paused) {
          shell.classList.add("is-idle");
        }
      }
      touchState = null;
    });
    shell.addEventListener("touchcancel", () => { touchState = null; });

    document.addEventListener("keydown", (event) => {
      if (event.defaultPrevented) return;
      const target = event.target;
      const control = target?.tagName === "INPUT" && ["range", "radio", "checkbox"].includes(target.type);
      const typing = target && !control && (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName));
      // Sliders and options keep their own keys; other shortcuts still work.
      if (typing || (control && (event.key === " " || event.key.startsWith("Arrow")))) return;
      if (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "d") {
        event.preventDefault();
        toggleStats();
        return;
      }
      if (!helpModal.hidden) {
        if (event.key === "Escape") {
          event.preventDefault();
          toggleHelp(false);
        }
        trapHelpFocus(event);
        return;
      }
      switch (event.key.toLowerCase()) {
        case " ":
          if (target?.closest("button, a, [role='button']")) return;
          event.preventDefault();
          togglePlay();
          break;
        case "k":
          event.preventDefault();
          togglePlay();
          break;
        case "arrowleft":
          event.preventDefault();
          seekBy(-10);
          break;
        case "arrowright":
          event.preventDefault();
          seekBy(10);
          break;
        case "arrowup":
          event.preventDefault();
          video.volume = clamp(video.volume + 0.05, 0, 1);
          video.muted = false;
          updateMuteState();
          break;
        case "arrowdown":
          event.preventDefault();
          video.volume = clamp(video.volume - 0.05, 0, 1);
          video.muted = video.volume === 0;
          updateMuteState();
          break;
        case "m":
          video.muted = !video.muted;
          updateMuteState();
          break;
        case "f":
          event.preventDefault();
          toggleFullscreen().catch((error) => console.warn(LOG_PREFIX, "Fullscreen failed", error));
          break;
        case "escape":
          if (panels.some((panel) => !panel.hidden)) closePanels();
          else if (document.body.classList.contains("theater-mode") && !document.fullscreenElement) toggleTheater();
          break;
      }
    });

    bindMediaEvents(video);
    // Rejected sources report on <source>, never on the video.
    video.querySelector("source")?.addEventListener("error", () => handleMediaError(video));

    buildSpeeds();
    applyStoredPrefs();
    tracksReady = loadTrackInfo();
    tracksReady.then(checkPlayable);
    if (video.networkState === 3) handleMediaError(video); // failed before this script loaded
    Array.from(speedGrid.children).forEach((child) => {
      child.classList.toggle("is-active", child.textContent === `${video.playbackRate}x`);
    });

    document.addEventListener("fullscreenchange", updateFullscreenIcon);
    document.addEventListener("webkitfullscreenchange", updateFullscreenIcon);
    document.addEventListener("mozfullscreenchange", updateFullscreenIcon);
    document.addEventListener("MSFullscreenChange", updateFullscreenIcon);

    loadHlsIfNeeded().finally(() => {
      shell.classList.add("is-ready");
      video.removeAttribute("controls");
      updatePlayState();
      showControls();
      if (window.lucide) window.lucide.createIcons();
    });

    window.addEventListener("pagehide", () => {
      subtitleSelectionId += 1;
      subtitleRequest?.abort();
      window.cancelAnimationFrame(rafId);
      window.clearTimeout(idleTimer);
      window.clearTimeout(hideGestureTimer);
      remux?.request?.abort();
      if (hlsInstance) hlsInstance.destroy();
      if (typeof video.destroy === "function") video.destroy().catch(() => undefined);
    });
  } catch (error) {
    console.error("[Amaterasu Player]", error);
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initAmaterasuPlayer, { once: true });
} else {
  initAmaterasuPlayer();
}
