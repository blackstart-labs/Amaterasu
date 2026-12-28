// Feeds the server's /remux stream (original video, chosen audio track as AAC)
// into the page's own <video> through Media Source Extensions, on the file's
// real timeline. The browser keeps doing the decoding, so switching audio only
// restarts the download.
(function () {
  "use strict";

  const Source = window.MediaSource || window.ManagedMediaSource; // iPhone only has the latter.
  const AHEAD = 40; // seconds buffered in front of the playhead
  const BEHIND = 30; // seconds kept behind it
  const MAX_RETRIES = 3;

  class AmaterasuRemuxStream {
    static supports(type) {
      return Boolean(type && Source && Source.isTypeSupported(type));
    }

    constructor(video, { url, type, duration }) {
      Object.assign(this, { video, url, type, duration });
      this.run = 0;
      this.retries = 0;
      this.retryMark = 0;
      this.ready = false;
      this.onSeeking = () => { if (this.buffer && !this.covers(this.video.currentTime)) this.restart(this.video.currentTime); };
      this.video.addEventListener("seeking", this.onSeeking);
    }

    /** Attach to the video and resolve once the first frame at `time` is decoded. */
    async open(audioIndex, time) {
      const { video } = this;
      this.audioIndex = audioIndex;
      this.media = new Source();
      this.objectUrl = URL.createObjectURL(this.media);
      video.disableRemotePlayback = true; // ManagedMediaSource requires it.
      const opened = new Promise((resolve) => this.media.addEventListener("sourceopen", resolve, { once: true }));
      video.src = this.objectUrl;
      await opened;
      if (this.duration > 0) this.media.duration = this.duration;
      this.buffer = this.media.addSourceBuffer(this.type);
      video.currentTime = time;
      await this.settled(() => this.restart(time));
      this.ready = true;
    }

    async selectAudio(audioIndex) {
      this.audioIndex = audioIndex;
      await this.settled(() => this.restart(this.video.currentTime));
    }

    /** Run `begin`, then wait until a frame can be shown or the stream fails. */
    settled(begin) {
      const { video } = this;
      return new Promise((resolve, reject) => {
        const finish = (error) => {
          window.clearTimeout(timer);
          window.clearInterval(poll);
          video.removeEventListener("canplay", onReady);
          video.removeEventListener("error", onError);
          this.reject = null;
          if (error) reject(error); else resolve();
        };
        const onReady = () => finish();
        const onError = () => finish(video.error || new Error("The converted stream could not be decoded"));
        const timer = window.setTimeout(() => finish(new Error("The converted stream took too long")), 30000);
        // A paused video may never repeat "canplay" after its buffer is replaced.
        const poll = window.setInterval(() => {
          if (this.fresh && video.readyState >= 2 && this.rangeAt(video.currentTime)) finish();
        }, 100);
        this.reject = finish;
        video.addEventListener("canplay", onReady);
        video.addEventListener("error", onError);
        begin();
      });
    }

    rangeAt(time) {
      const ranges = this.video.buffered;
      for (let index = 0; index < ranges.length; index += 1) {
        if (time >= ranges.start(index) - 0.1 && time <= ranges.end(index)) return [ranges.start(index), ranges.end(index)];
      }
      return null;
    }

    end() {
      const ranges = this.video.buffered;
      return ranges.length ? ranges.end(ranges.length - 1) : 0;
    }

    /** Buffered already, or about to arrive from the running download. */
    covers(time) {
      if (this.rangeAt(time)) return true;
      return !this.done && time >= this.from && time <= Math.max(this.end(), this.from) + 10;
    }

    idle() {
      return this.buffer.updating
        ? new Promise((resolve) => this.buffer.addEventListener("updateend", resolve, { once: true }))
        : Promise.resolve();
    }

    tick() {
      return new Promise((resolve) => window.setTimeout(resolve, 250));
    }

    async restart(time, keep = false) {
      const run = ++this.run;
      this.request?.abort();
      const request = this.request = new AbortController();
      // Start slightly early: audio begins exactly at `from`, and the playhead must be inside the buffer.
      this.from = Math.max(0, time - 1);
      this.done = false;
      this.fresh = false; // nothing from this download is buffered yet
      try {
        await this.idle();
        if (run !== this.run) return;
        if (this.media.readyState === "open") this.buffer.abort(); // drop a half-parsed fragment
        if (!keep && this.video.buffered.length) {
          this.buffer.remove(0, Infinity);
          await this.idle();
          if (run !== this.run) return;
        }
        const response = await fetch(`${this.url}?audio=${this.audioIndex}&t=${this.from.toFixed(3)}`, { signal: request.signal });
        if (!response.ok) throw new Error(`Converted stream failed: ${response.status}`);
        await this.pump(response.body.getReader(), run);
        if (run !== this.run) return;
        // A dropped connection can look like a normal end; resume unless this is the real one.
        if (this.duration > 0 && this.end() < this.duration - 5) throw new Error("Converted stream ended early");
        this.done = true;
        if (this.media.readyState === "open") this.media.endOfStream();
      } catch (error) {
        if (run !== this.run) return;
        request.abort();
        await this.recover(error, run);
      }
    }

    async recover(error, run) {
      const end = this.end();
      if (end > this.retryMark + 10 || end < this.retryMark) this.retries = 0;
      this.retryMark = end;
      if (!this.video.error && this.retries < MAX_RETRIES && (this.ready || end > 0)) {
        this.retries += 1;
        await new Promise((resolve) => window.setTimeout(resolve, this.retries * 500));
        if (run === this.run) this.restart(this.rangeAt(this.video.currentTime) ? end : this.video.currentTime, true);
        return;
      }
      if (this.reject) this.reject(error);
      else if (this.done === false && this.media.readyState === "open") {
        // Near the end the container's duration may simply be wrong; otherwise surface a network error.
        this.done = true;
        this.media.endOfStream(this.duration - end < 30 ? undefined : "network");
      }
    }

    async pump(reader, run) {
      for (;;) {
        for (;;) {
          const range = this.rangeAt(this.video.currentTime);
          if (run !== this.run || !range || range[1] - this.video.currentTime < AHEAD) break;
          await this.tick();
        }
        if (run !== this.run) return;
        const { done, value } = await reader.read();
        if (done || run !== this.run) return;
        await this.append(value, run);
      }
    }

    async append(chunk, run) {
      while (run === this.run) {
        const old = this.video.currentTime - BEHIND;
        if (this.video.buffered.length && this.video.buffered.start(0) < old - BEHIND) {
          this.buffer.remove(0, old);
          await this.idle();
          if (run !== this.run) return;
        }
        try {
          this.buffer.appendBuffer(chunk);
          await this.idle();
          if (run === this.run) {
            this.fresh = true;
            this.skipGap();
          }
          return;
        } catch (error) {
          if (error.name !== "QuotaExceededError") throw error;
          await this.tick(); // full: wait for playback to free space
        }
      }
    }

    /** Some files start a few frames late; do not wait for data that will never come. */
    skipGap() {
      const { video } = this;
      if (this.rangeAt(video.currentTime)) return;
      for (let index = 0; index < video.buffered.length; index += 1) {
        const start = video.buffered.start(index);
        if (start > video.currentTime && start - video.currentTime < 2) {
          video.currentTime = start + 0.01;
          return;
        }
      }
    }

    /** Stop and hand the element back to its original source. */
    destroy() {
      this.run += 1;
      this.request?.abort();
      this.video.removeEventListener("seeking", this.onSeeking);
      URL.revokeObjectURL(this.objectUrl);
      this.video.removeAttribute("src");
      this.video.load();
    }
  }

  window.AmaterasuRemuxStream = AmaterasuRemuxStream;
})();
