"use strict";

(() => {
  const video = document.querySelector("#camera-video");
  const overlay = document.querySelector("#video-overlay");
  const label = document.querySelector("#video-state");
  const toggle = document.querySelector("#video-toggle");
  const fullscreen = document.querySelector("#video-fullscreen");
  const sound = document.querySelector("#video-sound");
  const soundIcon = sound.querySelector(".audio-icon");
  const soundAction = sound.querySelector(".audio-action");
  const quality = document.querySelector("#video-quality");
  const resolution = document.querySelector("#video-resolution");
  const profileNames = {hd: "高清", sd: "标清", configured: "原画面"};
  const actions = sound.closest(".video-actions");
  const desktopActions = document.querySelector("#video-actions-desktop");
  const mobileActions = document.querySelector("#video-actions-mobile");
  const compactLayout = window.matchMedia(
    "(max-width: 760px) and (orientation: portrait), (orientation: landscape) and (max-height: 520px)"
  );

  function placeActions() {
    const slot = compactLayout.matches ? mobileActions : desktopActions;
    if (actions.parentElement !== slot) slot.append(actions);
  }

  if (compactLayout.addEventListener) compactLayout.addEventListener("change", placeActions);
  else compactLayout.addListener(placeActions);
  placeActions();

  let current = null;
  let checking = null;
  let available = false;
  let paused = false;
  let posting = null;
  let config = null;
  let selected = null;
  let lastGood = null;

  function readProfile() {
    try { return localStorage.getItem("cloudcar-video-profile"); }
    catch (_) { return null; }
  }

  function rememberProfile(profile) {
    try { localStorage.setItem("cloudcar-video-profile", profile); }
    catch (_) {}
  }

  function configure(data) {
    const profiles = ["hd", "sd", "configured"].filter(key => data.profiles?.includes(key));
    const fallback = profiles.includes(data.default_profile) ? data.default_profile : null;
    if (!selected) {
      const saved = readProfile();
      selected = profiles.includes(saved) ? saved : fallback;
    } else if (!profiles.includes(selected)) {
      selected = fallback;
    }
    config = {audio: data.audio !== false, defaultProfile: fallback};
    quality.replaceChildren(...profiles.map(key => new Option(profileNames[key], key)));
    quality.value = selected;
    quality.parentElement.hidden = profiles.length < 2;
    quality.disabled = false;
  }

  function updateSound() {
    const track = current?.stream.getAudioTracks()[0];
    const hasAudio = track?.readyState === "live";
    sound.disabled = !hasAudio || track.muted;
    const audible = Boolean(hasAudio && !track.muted && !video.muted);
    sound.setAttribute("aria-pressed", String(audible));
    const action = !hasAudio && current?.answered ? "无音轨" :
      hasAudio && track.muted ? "等待音频" : audible ? "静音" : "开启音频";
    sound.setAttribute("aria-label", action);
    sound.dataset.audio = !hasAudio && current?.answered ? "absent" : "available";
    soundIcon.textContent = audible ? "🔊" : "🔇";
    soundAction.textContent = action;
  }

  const messages = {
    missing: "OneCloud 未安装 MediaMTX",
    disabled: "视频已关闭",
    audio_config: "Opus 模式需要 Linux 和带 libopus 的 FFmpeg",
    starting: "MediaMTX 尚在启动，请点重试视频",
    stopped: "MediaMTX 已退出，请检查终端提示",
    binary_failed: "MediaMTX 无法执行，请核对 OneCloud 的 ARM 架构与 Linux 系统",
    media_config: "MediaMTX 拒绝了配置，请核对版本",
    video_port_busy: "OneCloud 的视频端口已被占用",
    key_required: "请重新扫描配对二维码",
    inactive: "网页已休眠，请返回前台后重试",
    not_found: "网页找不到视频接口，请确认已启动新版",
    rtsp_auth: "小车拒绝 RTSP 密码，请核对用户名和密码",
    rtsp_offline: "OneCloud 无法连到小车的 RTSP 服务",
    rtsp_path: "小车没有提供这个 RTSP 码流",
    rtsp_no_stream: "小车暂未提供 RTSP 画面，请核对码流",
    video_codec: "浏览器与小车码流协商失败",
    media_bridge: "OneCloud 的 MediaMTX 视频接口未响应",
    invalid_offer: "浏览器生成的视频连接参数无效",
  };

  function show(message, live = false) {
    delete label.dataset.attention;
    overlay.hidden = live;
    overlay.textContent = message;
    label.textContent = live ? "播放中" : message;
    label.dataset.live = String(live);
    fullscreen.disabled = !live;
  }

  function showPlaybackNotice(message) {
    label.textContent = message;
    label.dataset.attention = "";
  }

  function closeSession(path, owner) {
    if (path) {
      fetch(path, {method: "DELETE", headers: {"X-Car-Client": owner}, keepalive: true})
        .catch(() => {});
    }
  }

  function stop() {
    const session = current;
    current = null;
    if (session) {
      session.peer.close();
      clearTimeout(session.lost);
      clearTimeout(session.firstFrame);
      closeSession(session.path, session.owner);
    }
    video.srcObject = null;
    video.muted = true;
    resolution.textContent = "";
    updateSound();
    video.controls = false;
    toggle.textContent = "播放视频";
  }

  function fail(message) {
    const failed = current;
    stop();
    if (failed && !failed.played && failed.rollback && available && !paused) {
      selected = failed.rollback;
      quality.value = selected;
      void start(config.audio, null, `清晰度切换失败，已恢复${profileNames[selected]}`);
      return;
    }
    quality.disabled = false;
    show(message);
    toggle.hidden = false;
    toggle.textContent = "重试视频";
  }

  function gather(peer) {
    if (peer.iceGatheringState === "complete") return Promise.resolve();
    return new Promise(resolve => {
      function finish() {
        clearTimeout(timer);
        peer.removeEventListener("icegatheringstatechange", check);
        resolve();
      }
      function check() {
        if (peer.iceGatheringState === "complete") finish();
      }
      const timer = setTimeout(finish, 2200);
      peer.addEventListener("icegatheringstatechange", check);
      check();
    });
  }

  async function start(receiveAudio, rollback = null, notice = "") {
    if (posting) await posting.catch(() => {});
    if (current || !available || document.hidden || paused) return;
    let peer;
    try {
      peer = new RTCPeerConnection({iceServers: []});
      peer.addTransceiver("video", {direction: "recvonly"});
      if (receiveAudio) peer.addTransceiver("audio", {direction: "recvonly"});
    } catch (error) {
      if (peer) peer.close();
      fail(`浏览器无法初始化 WebRTC（${error.name || "未知错误"}）`);
      return;
    }
    const session = {
      peer, owner: client, abort: new AbortController(), stream: new MediaStream(),
      path: "", lost: null, firstFrame: null, needsTap: false, answered: false,
      profile: selected, rollback, notice, played: false,
    };
    current = session;
    quality.disabled = true;
    video.muted = true;
    video.srcObject = session.stream;
    updateSound();
    toggle.hidden = false;
    toggle.textContent = "暂停视频";
    show(rollback ? "正在切换清晰度…" : notice ? "正在恢复原画面…" : "正在连接小车摄像头…");
    peer.ontrack = ({track}) => {
      if (current !== session) return;
      if (track.kind === "audio") {
        const update = () => {
          if (current !== session) return;
          // A negotiated receiver can stay muted forever when the source has no audio.
          if (track.readyState === "ended") {
            session.stream.removeTrack(track);
            video.muted = true;
          } else if (!track.muted) {
            session.stream.addTrack(track);
          }
          updateSound();
        };
        for (const type of ["mute", "unmute", "ended"]) track.addEventListener(type, update);
        update();
        return;
      }
      session.stream.addTrack(track);
      video.play().catch(() => {
        if (current === session) {
          session.needsTap = true;
          clearTimeout(session.firstFrame);
          video.controls = true;
          overlay.hidden = true;
          showPlaybackNotice("轻点画面播放");
        }
      });
    };

    peer.onconnectionstatechange = () => {
      if (current !== session) return;
      clearTimeout(session.lost);
      if (peer.connectionState === "failed") {
        fail("视频连接失败，请检查局域网或 OneCloud 防火墙");
      } else if (peer.connectionState === "disconnected") {
        session.lost = setTimeout(() => {
          if (current === session && peer.connectionState === "disconnected") {
            fail("视频连接中断");
          }
        }, 4000);
      }
    };

    const timedOut = setTimeout(() => {
      session.abort.abort();
      if (current === session) fail("视频连接超时");
    }, 18000);

    try {
      await peer.setLocalDescription(await peer.createOffer());
      await gather(peer);
      if (current !== session) return;
      const headers = {"X-Car-Client": session.owner, "Content-Type": "application/sdp"};
      if (session.profile) headers["X-Car-Stream"] = session.profile;
      const pending = fetch("/api/video/whep", {
        method: "POST",
        headers,
        body: peer.localDescription.sdp,
        signal: session.abort.signal,
      });
      posting = pending;
      const response = await pending.finally(() => {
        if (posting === pending) posting = null;
      });
      const location = response.headers.get("Location") || "";
      if (response.status !== 201) {
        const details = await response.json().catch(() => ({}));
        if (current === session) {
          if (receiveAudio && details.error === "video_codec") {
            stop();
            void start(false, session.rollback, session.notice);
            return;
          }
          fail(messages[details.error] || `OneCloud 视频接口返回 HTTP ${response.status}`);
        }
        return;
      }
      if (!/^\/api\/video\/whep\/[a-f0-9-]{36}$/i.test(location)) {
        if (current === session) fail("OneCloud 没有返回有效的视频会话");
        return;
      }
      session.path = location;
      if (current !== session) {
        closeSession(location, session.owner);
        return;
      }
      const sdp = await response.text();
      try {
        await peer.setRemoteDescription({type: "answer", sdp});
      } catch (error) {
        if (current !== session) return;
        if (!receiveAudio) throw error;
        stop();
        void start(false, session.rollback, session.notice);
        return;
      }
      if (current !== session) return;
      session.answered = true;
      updateSound();
      markLive();
      if (!video.videoWidth && !session.needsTap) {
        session.firstFrame = setTimeout(() => {
          if (current === session && !video.videoWidth) fail("没有收到视频数据");
        }, 12000);
      }
    } catch (error) {
      if (current === session) fail(`WebRTC 视频协商失败（${error.name || "未知错误"}）`);
    } finally {
      clearTimeout(timedOut);
    }
  }

  function markLive() {
    if (!current?.answered || !video.videoWidth || video.paused ||
        video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) return;
    clearTimeout(current.firstFrame);
    video.controls = false;
    show("", true);
    resolution.textContent = `${video.videoWidth}×${video.videoHeight}`;
    quality.disabled = false;
    if (!current.played) {
      current.played = true;
      lastGood = current.profile;
      if (lastGood) rememberProfile(lastGood);
    }
    if (current.notice) showPlaybackNotice(current.notice);
  }
  video.addEventListener("playing", markLive);
  video.addEventListener("resize", markLive);
  video.addEventListener("volumechange", updateSound);

  quality.addEventListener("change", () => {
    if (!config) return;
    selected = quality.value;
    if (paused || !available) return;
    stop();
    const rollback = lastGood || config.defaultProfile;
    void start(config.audio, rollback !== selected ? rollback : null);
  });

  sound.addEventListener("click", () => {
    if (!current || sound.disabled) return;
    const session = current;
    video.muted = !video.muted;
    updateSound();
    if (video.muted) return;
    // Keep play() in the click handler for Safari's user-gesture policy.
    video.play().catch(() => {
      if (current !== session || video.muted) return;
      video.muted = true;
      updateSound();
      showPlaybackNotice("声音未开启，请再点一次");
      void video.play().catch(() => {});
    });
  });

  toggle.addEventListener("click", () => {
    paused = Boolean(current || checking);
    if (paused) {
      cancelCheck();
      stop();
      quality.disabled = false;
      show("视频已暂停");
    } else {
      void checkAndStart();
    }
  });
  fullscreen.addEventListener("click", async () => {
    try {
      if (typeof video.webkitEnterFullscreen === "function") video.webkitEnterFullscreen();
      else if (video.requestFullscreen) await video.requestFullscreen();
      else if (video.webkitRequestFullscreen) video.webkitRequestFullscreen();
    } catch (_) { showPlaybackNotice("当前浏览器无法全屏"); }
  });
  function cancelCheck() {
    if (checking) checking.abort();
    checking = null;
  }

  window.addEventListener("cloudcar:active", event => {
    available = event.detail;
    if (!available) {
      cancelCheck();
      stop();
      quality.disabled = true;
      show(paused ? "视频已暂停" : "等待网页回到前台");
    } else if (!paused) {
      void checkAndStart();
    }
  });

  async function checkAndStart() {
    if (checking || current || !available || document.hidden || paused) return;
    if (!window.RTCPeerConnection) {
      show("当前浏览器不支持 WebRTC");
      return;
    }
    const abort = new AbortController();
    checking = abort;
    const timer = setTimeout(() => abort.abort(), 3000);
    try {
      const response = await fetch("/api/video", {
        headers: {"X-Car-Client": client}, cache: "no-store", signal: abort.signal,
      });
      const data = await response.json().catch(() => ({}));
      if (checking !== abort) return;
      if (data.mode === "ready" && response.ok) {
        configure(data);
        const rollback = lastGood || config.defaultProfile;
        void start(config.audio, rollback !== selected ? rollback : null);
      } else {
        fail(messages[data.error || data.mode] || `OneCloud 视频接口返回 HTTP ${response.status}`);
      }
    } catch (error) {
      if (checking === abort) {
        fail(error.name === "AbortError" ? "连接 OneCloud 视频接口超时" : "浏览器无法连接 OneCloud 视频接口");
      }
    } finally {
      clearTimeout(timer);
      if (checking === abort) checking = null;
    }
  }
})();
