(function () {
  const archiveList = document.getElementById("archiveList");
  const chatTitle = document.getElementById("chatTitle");
  const chatSubtitle = document.getElementById("chatSubtitle");
  const chatAvatar = document.getElementById("chatAvatar");
  const messagesEl = document.getElementById("messages");
  const messagesScroll = document.getElementById("messagesScroll");
  const messagesWrap = document.getElementById("messagesWrap");
  const emptyState = document.getElementById("emptyState");
  const loadOlder = document.getElementById("loadOlder");
  const sidebar = document.getElementById("sidebar");
  const btnBack = document.getElementById("btnBack");
  const lightbox = document.getElementById("lightbox");
  const lightboxImg = document.getElementById("lightboxImg");
  const lightboxClose = document.getElementById("lightboxClose");
  const btnSyncAll = document.getElementById("btnSyncAll");
  const btnSyncCheck = document.getElementById("btnSyncCheck");
  const btnSyncRun = document.getElementById("btnSyncRun");
  const btnSyncCancel = document.getElementById("btnSyncCancel");
  const syncBanner = document.getElementById("syncBanner");
  const syncBannerText = document.getElementById("syncBannerText");

  let currentSlug = null;
  let archiveNewMap = {};
  let syncPollTimer = null;
  let lastCheckResult = null;
  let currentInfo = null;
  let oldestId = null;
  let loading = false;
  let hasMore = true;
  let replyMap = new Map();
  let isGroup = false;

  const params = new URLSearchParams(location.search);
  const initialSlug = params.get("chat");

  function esc(s) {
    if (!s) return "";
    const d = document.createElement("div");
    d.textContent = s;
    return d.innerHTML;
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  }

  function formatDateLabel(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const today = new Date();
    const y = new Date(today);
    y.setDate(y.getDate() - 1);
    if (d.toDateString() === today.toDateString()) return "Сегодня";
    if (d.toDateString() === y.toDateString()) return "Вчера";
    return d.toLocaleDateString("ru-RU", {
      day: "numeric",
      month: "long",
      year: d.getFullYear() !== today.getFullYear() ? "numeric" : undefined,
    });
  }

  function avatarPlaceholder(title) {
    const ch = (title || "?").trim().charAt(0).toUpperCase() || "?";
    return '<div class="avatar-placeholder">' + esc(ch) + "</div>";
  }

  async function api(path) {
    const r = await fetch(path);
    if (!r.ok) {
      let msg = "HTTP " + r.status;
      const ct = r.headers.get("content-type") || "";
      if (ct.indexOf("application/json") >= 0) {
        try {
          const j = await r.json();
          if (j && j.error) msg = j.error;
        } catch (e) {
          /* ignore */
        }
      } else {
        const t = await r.text().catch(function () {
          return "";
        });
        if (t && t.indexOf("<!DOCTYPE") < 0 && t.indexOf("<html") < 0) {
          msg += ": " + t.slice(0, 120);
        } else if (r.status === 404) {
          msg =
            "Страница не найдена. Закройте вкладку и снова нажмите «Открыть в просмотрщике» в программе.";
        }
      }
      throw new Error(msg);
    }
    return r.json();
  }

  async function apiPost(path, body) {
    const r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    if (!r.ok) {
      let msg = "HTTP " + r.status;
      const ct = r.headers.get("content-type") || "";
      if (ct.indexOf("application/json") >= 0) {
        try {
          const j = await r.json();
          if (j && j.error) msg = j.error;
        } catch (e) {
          /* ignore */
        }
      }
      throw new Error(msg);
    }
    return r.json();
  }

  function setSyncBanner(text, showCancel) {
    if (!text) {
      syncBanner.hidden = true;
      btnSyncCancel.hidden = true;
      return;
    }
    syncBannerText.textContent = text;
    syncBanner.hidden = false;
    btnSyncCancel.hidden = !showCancel;
  }

  function setSyncButtonsBusy(busy) {
    btnSyncAll.disabled = busy;
    btnSyncCheck.disabled = busy;
    btnSyncRun.disabled = busy;
  }

  function updateSyncButtonsFromCheck(result) {
    lastCheckResult = result;
    if (!currentSlug) {
      btnSyncCheck.hidden = true;
      btnSyncRun.hidden = true;
      return;
    }
    btnSyncCheck.hidden = false;
    if (result && result.has_new) {
      btnSyncRun.hidden = false;
      btnSyncRun.textContent =
        result.estimated_new > 0
          ? "Загрузить (~" + result.estimated_new + "+)"
          : "Загрузить";
    } else {
      btnSyncRun.hidden = true;
    }
  }

  function stopSyncPoll() {
    if (syncPollTimer) {
      clearInterval(syncPollTimer);
      syncPollTimer = null;
    }
  }

  function formatSyncProgress(p) {
    if (!p) return "Загрузка…";
    let s = "Загрузка";
    if (p.message_total) {
      s += " " + p.message_index + "/" + p.message_total;
    }
    if (p.new_count) s += " · новых " + p.new_count;
    return s;
  }

  async function reloadCurrentChat() {
    if (!currentSlug) return;
    oldestId = null;
    hasMore = true;
    replyMap = new Map();
    messagesEl.innerHTML = "";
    const info = await api("/api/archive/" + encodeURIComponent(currentSlug));
    currentInfo = info;
    let sub = info.message_count + " сообщений";
    if (info.parent_chat_title) {
      sub = info.parent_chat_title + " · " + sub;
    }
    chatSubtitle.textContent = sub;
    await loadMessages(true);
    await loadArchives();
  }

  async function checkCurrentArchive() {
    if (!currentSlug) return;
    setSyncButtonsBusy(true);
    setSyncBanner("Проверка новых сообщений в Telegram…", false);
    try {
      const result = await apiPost("/api/sync/check", { slug: currentSlug });
      archiveNewMap[currentSlug] = !!result.has_new;
      updateSyncButtonsFromCheck(result);
      setSyncBanner(result.message || "Готово", false);
      if (!result.has_new) {
        setTimeout(function () {
          setSyncBanner("");
        }, 3500);
      }
    } catch (e) {
      setSyncBanner("Ошибка: " + e.message, false);
      updateSyncButtonsFromCheck(null);
    } finally {
      setSyncButtonsBusy(false);
    }
  }

  async function checkAllArchives() {
    setSyncButtonsBusy(true);
    setSyncBanner("Проверка всех архивов…", false);
    try {
      const data = await apiPost("/api/sync/check", {});
      archiveNewMap = {};
      if (data.archives) {
        for (let i = 0; i < data.archives.length; i++) {
          const a = data.archives[i];
          archiveNewMap[a.slug] = !!a.has_new;
        }
      }
      await loadArchives();
      const msg =
        data.with_new > 0
          ? "Новые сообщения в " + data.with_new + " из " + data.total + " чатов"
          : "Во всех архивах актуально";
      setSyncBanner(msg, false);
      setTimeout(function () {
        setSyncBanner("");
      }, 4000);
      if (currentSlug && archiveNewMap[currentSlug]) {
        const row = (data.archives || []).find(function (x) {
          return x.slug === currentSlug;
        });
        updateSyncButtonsFromCheck(row || { has_new: true });
      }
    } catch (e) {
      setSyncBanner("Ошибка: " + e.message, false);
    } finally {
      setSyncButtonsBusy(false);
    }
  }

  async function startSyncDownload() {
    if (!currentSlug) return;
    setSyncButtonsBusy(true);
    setSyncBanner("Запуск загрузки…", true);
    try {
      const res = await apiPost("/api/sync/run", { slug: currentSlug });
      if (!res.ok) {
        throw new Error(res.error || "Не удалось запустить синхронизацию");
      }
      pollSyncJob();
    } catch (e) {
      setSyncBanner("Ошибка: " + e.message, false);
      setSyncButtonsBusy(false);
    }
  }

  function pollSyncJob() {
    stopSyncPoll();
    syncPollTimer = setInterval(async function () {
      try {
        const st = await api("/api/sync/status");
        if (st.status === "running") {
          setSyncBanner(formatSyncProgress(st.progress), true);
          return;
        }
        stopSyncPoll();
        setSyncButtonsBusy(false);
        btnSyncCancel.hidden = true;
        if (st.status === "done" && st.result) {
          const n = st.result.new_count || 0;
          archiveNewMap[currentSlug] = false;
          setSyncBanner(
            n > 0
              ? "Загружено новых сообщений: " + n
              : "Новых сообщений не было",
            false
          );
          updateSyncButtonsFromCheck({ has_new: false });
          await reloadCurrentChat();
          setTimeout(function () {
            setSyncBanner("");
          }, 5000);
        } else if (st.status === "error") {
          setSyncBanner("Ошибка: " + (st.error || "синхронизация"), false);
        } else {
          setSyncBanner("");
        }
      } catch (e) {
        stopSyncPoll();
        setSyncButtonsBusy(false);
        setSyncBanner("Ошибка: " + e.message, false);
      }
    }, 600);
  }

  btnSyncAll.addEventListener("click", function () {
    checkAllArchives();
  });
  btnSyncCheck.addEventListener("click", function () {
    checkCurrentArchive();
  });
  btnSyncRun.addEventListener("click", function () {
    startSyncDownload();
  });
  btnSyncCancel.addEventListener("click", async function () {
    try {
      await apiPost("/api/sync/cancel", {});
      setSyncBanner("Остановка…", false);
    } catch (e) {
      setSyncBanner("Ошибка: " + e.message, false);
    }
  });

  function showNoMessagesHint(info) {
    const hint = document.createElement("div");
    hint.className = "no-messages-hint";
    if (info && info.message_count > 0) {
      hint.textContent =
        "Сообщения есть в базе (" +
        info.message_count +
        "), но не отобразились. Обновите страницу (F5).";
    } else if (info && info.parent_chat_title) {
      hint.textContent =
        "В этой подгруппе пока нет сохранённых сообщений.\n\n" +
        "В программе: «Настройка» → выберите группу → отметьте подгруппу → «Сохранить чат в архив».";
    } else {
      hint.textContent =
        "В этом архиве нет сообщений. Сохраните чат в программе ещё раз.";
    }
    messagesEl.appendChild(hint);
  }

  async function loadArchives() {
    const data = await api("/api/archives");
    archiveList.innerHTML = "";
    for (const a of data.archives) {
      const el = document.createElement("div");
      el.className = "archive-item" + (a.slug === currentSlug ? " active" : "");
      el.dataset.slug = a.slug;
      const img = a.photo_url
        ? '<img src="' + esc(a.photo_url) + '" alt="" />'
        : avatarPlaceholder(a.title);
      const badge = archiveNewMap[a.slug]
        ? '<span class="archive-badge">новые</span>'
        : "";
      el.innerHTML =
        img +
        '<div class="archive-meta"><div class="title">' +
        esc(a.title) +
        '</div><div class="sub">' +
        a.message_count +
        " сообщ.</div></div>" +
        badge;
      el.addEventListener("click", function () {
        openChat(a.slug);
      });
      archiveList.appendChild(el);
    }
    if (initialSlug && !currentSlug) {
      openChat(initialSlug);
    }
  }

  function showMobileChat() {
    if (window.innerWidth <= 768) {
      sidebar.classList.add("hidden-mobile");
      btnBack.hidden = false;
    }
  }

  function showMobileList() {
    if (window.innerWidth <= 768) {
      sidebar.classList.remove("hidden-mobile");
      btnBack.hidden = true;
    }
  }

  btnBack.addEventListener("click", function () {
    currentSlug = null;
    currentInfo = null;
    messagesWrap.hidden = true;
    emptyState.hidden = false;
    btnSyncCheck.hidden = true;
    btnSyncRun.hidden = true;
    setSyncBanner("");
    showMobileList();
    loadArchives();
  });

  async function openChat(slug) {
    currentSlug = slug;
    oldestId = null;
    hasMore = true;
    replyMap = new Map();
    messagesEl.innerHTML = "";
    emptyState.hidden = true;
    messagesWrap.hidden = false;
    showMobileChat();

    try {
      const info = await api("/api/archive/" + encodeURIComponent(slug));
      currentInfo = info;
      isGroup = info.chat_type !== "private";
      chatTitle.textContent = info.title;
      let sub = info.message_count + " сообщений";
      if (info.parent_chat_title) {
        sub = info.parent_chat_title + " · " + sub;
      }
      chatSubtitle.textContent = sub;
      if (info.photo_url) {
        chatAvatar.src = info.photo_url;
        chatAvatar.hidden = false;
      } else {
        chatAvatar.hidden = true;
      }

      history.replaceState(null, "", "?chat=" + encodeURIComponent(slug));
      btnSyncCheck.hidden = false;
      btnSyncRun.hidden = true;
      await loadArchives();
      await loadMessages(true);
      checkCurrentArchive();
    } catch (e) {
      chatSubtitle.textContent = "Ошибка: " + e.message;
      showNoMessagesHint(null);
    }
  }

  function insertDateSeparator(iso) {
    const sep = document.createElement("div");
    sep.className = "date-separator";
    sep.textContent = formatDateLabel(iso);
    sep.dataset.date = iso.slice(0, 10);
    messagesEl.insertBefore(sep, messagesEl.firstChild);
  }

  function needsDateSeparator(iso) {
    const day = iso.slice(0, 10);
    const first = messagesEl.querySelector(".date-separator");
    if (!first) return true;
    return first.dataset.date !== day;
  }

  function buildBubble(m) {
    const row = document.createElement("div");
    row.className = "msg-row " + (m.is_outgoing ? "outgoing" : "incoming");
    if (isGroup && !m.is_outgoing && m.sender_name) {
      row.classList.add("has-sender-name");
    }

    const wrap = document.createElement("div");
    wrap.className = "bubble-wrap";

    if (isGroup && !m.is_outgoing && m.sender_name) {
      const sn = document.createElement("div");
      sn.className = "sender-name";
      sn.textContent = m.sender_name;
      wrap.appendChild(sn);
    }

    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.dataset.msgId = String(m.message_id);

    if (m.reply_to_msg_id && replyMap.has(m.reply_to_msg_id)) {
      const rp = document.createElement("div");
      rp.className = "reply-preview";
      rp.textContent = replyMap.get(m.reply_to_msg_id).slice(0, 120);
      bubble.appendChild(rp);
    }

    if (m.media_type === "photo" && m.media_url) {
      const media = document.createElement("div");
      media.className = "bubble-media";
      const img = document.createElement("img");
      img.src = m.media_url;
      img.alt = "";
      img.loading = "lazy";
      img.addEventListener("click", function () {
        openLightbox(m.media_url);
      });
      media.appendChild(img);
      bubble.appendChild(media);
    } else if (
      (m.media_type === "video" ||
        m.media_type === "animation" ||
        m.media_type === "round_video") &&
      m.media_url
    ) {
      const media = document.createElement("div");
      media.className = "bubble-media";
      const vid = document.createElement("video");
      vid.src = m.media_url;
      vid.controls = true;
      vid.preload = "metadata";
      if (m.media_type === "animation") {
        vid.loop = true;
        vid.muted = true;
        vid.autoplay = true;
        vid.playsInline = true;
      }
      if (m.media_type === "round_video") {
        vid.classList.add("round-video");
      }
      media.appendChild(vid);
      bubble.appendChild(media);
    } else if (
      (m.media_type === "sticker" ||
        (m.media_type === "photo" && m.media_mime && m.media_mime.includes("webp"))) &&
      m.media_url
    ) {
      const media = document.createElement("div");
      media.className = "bubble-media bubble-sticker";
      const img = document.createElement("img");
      img.src = m.media_url;
      img.alt = "Стикер";
      img.loading = "lazy";
      media.appendChild(img);
      bubble.appendChild(media);
    } else if (m.media_type === "document" && m.media_url) {
      const media = document.createElement("div");
      media.className = "bubble-media bubble-file";
      const a = document.createElement("a");
      a.href = m.media_url;
      a.target = "_blank";
      a.rel = "noopener";
      a.className = "file-link";
      a.textContent = m.media_filename || "Скачать файл";
      media.appendChild(a);
      bubble.appendChild(media);
    } else if (
      (m.media_type === "voice" || m.media_type === "audio") &&
      m.media_url
    ) {
      const media = document.createElement("div");
      media.className = "bubble-media bubble-audio";
      const aud = document.createElement("audio");
      aud.src = m.media_url;
      aud.controls = true;
      aud.preload = "metadata";
      if (m.media_type === "voice") {
        aud.classList.add("voice-message");
      }
      media.appendChild(aud);
      const cap = document.createElement("div");
      cap.className = "audio-label";
      cap.textContent =
        m.media_type === "voice" ? "Голосовое сообщение" : "Аудио";
      media.appendChild(cap);
      bubble.appendChild(media);
    }

    const preview = (m.text || "").trim() || (m.media_type ? "" : "");
    if (preview) {
      replyMap.set(m.message_id, preview);
    } else if (m.media_type === "voice") {
      replyMap.set(m.message_id, "Голосовое");
    } else if (m.media_type === "audio") {
      replyMap.set(m.message_id, "Аудио");
    }

    if (m.text) {
      const t = document.createElement("div");
      t.className = "text";
      t.textContent = m.text;
      bubble.appendChild(t);
    } else if (m.media_type === "sticker" && !m.media_url) {
      const t = document.createElement("div");
      t.className = "text";
      t.textContent = "Стикер (не сохранён)";
      bubble.appendChild(t);
    } else if (m.media_type === "animation" && !m.media_url) {
      const t = document.createElement("div");
      t.className = "text";
      t.textContent = "GIF (не сохранён)";
      bubble.appendChild(t);
    } else if (m.media_type === "document" && !m.media_url) {
      const t = document.createElement("div");
      t.className = "text";
      t.textContent = "Документ (файл не сохранён)";
      bubble.appendChild(t);
    } else if (
      (m.media_type === "audio" || m.media_type === "voice") &&
      !m.media_url
    ) {
      const t = document.createElement("div");
      t.className = "text";
      t.textContent =
        m.media_type === "voice"
          ? "Голосовое (файл не сохранён)"
          : "Аудио (файл не сохранён)";
      bubble.appendChild(t);
    } else if (m.media_type && !m.media_url) {
      const t = document.createElement("div");
      t.className = "text";
      t.textContent =
        m.media_type === "video" ? "Видео (файл не сохранён)" : "Медиа";
      bubble.appendChild(t);
    }

    const time = document.createElement("span");
    time.className = "time";
    time.textContent = formatTime(m.date_utc);
    bubble.appendChild(time);

    wrap.appendChild(bubble);
    row.appendChild(wrap);
    return row;
  }

  async function loadMessages(initial) {
    if (!currentSlug || loading || (!hasMore && !initial)) return;
    loading = true;
    loadOlder.hidden = false;

    try {
      let url =
        "/api/archive/" +
        encodeURIComponent(currentSlug) +
        "/messages?limit=50";
      if (!initial && oldestId) {
        url += "&before_id=" + oldestId;
      }

      const data = await api(url);
      hasMore = data.has_more;
      const msgs = data.messages || [];
      if (!msgs.length) {
        if (initial) {
          showNoMessagesHint(currentInfo || data);
        }
        loadOlder.hidden = true;
        return;
      }

      const scrollBox = messagesScroll || messagesEl;
      const prevHeight = scrollBox.scrollHeight;
      const prevTop = scrollBox.scrollTop;

      let lastDay = null;
      for (let i = msgs.length - 1; i >= 0; i--) {
        const m = msgs[i];
        const day = (m.date_utc || "").slice(0, 10);
        if (day && day !== lastDay) {
          if (needsDateSeparator(m.date_utc) || initial) {
            insertDateSeparator(m.date_utc);
          }
          lastDay = day;
        }
        const node = buildBubble(m);
        messagesEl.insertBefore(node, messagesEl.firstChild);
      }

      oldestId = msgs[0].message_id;

      if (initial) {
        requestAnimationFrame(function () {
          scrollBox.scrollTop = scrollBox.scrollHeight;
        });
      } else {
        scrollBox.scrollTop = scrollBox.scrollHeight - prevHeight + prevTop;
      }

      loadOlder.hidden = !hasMore;
    } catch (e) {
      if (initial) {
        const err = document.createElement("div");
        err.className = "no-messages-hint";
        err.textContent = "Ошибка загрузки: " + e.message;
        messagesEl.appendChild(err);
      }
    } finally {
      loading = false;
    }
  }

  (messagesScroll || messagesEl).addEventListener("scroll", function () {
    const box = messagesScroll || messagesEl;
    if (box.scrollTop < 80 && hasMore && !loading) {
      loadMessages(false);
    }
  });

  function openLightbox(url) {
    lightboxImg.src = url;
    lightbox.hidden = false;
  }

  lightboxClose.addEventListener("click", function () {
    lightbox.hidden = true;
    lightboxImg.src = "";
  });
  lightbox.addEventListener("click", function (e) {
    if (e.target === lightbox) {
      lightbox.hidden = true;
      lightboxImg.src = "";
    }
  });

  loadArchives().catch(function (e) {
    archiveList.innerHTML =
      '<p style="padding:16px;color:#f66">Ошибка: ' + esc(String(e)) + "</p>";
  });
})();
