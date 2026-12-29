"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const demoTasks = {
    codex: "hello",
    research: "整理今天的行业动态",
  };
  const testTask = "只回复 5831";
  const loginPath = "/api/cloud/login";
  const deviceUrl = "https://auth.openai.com/codex/device";
  const loginHints = {
    signed_in:"Codex 已登录。本页退出后，服务仍保留登录。",
    signed_out:"先核对上方指纹，再用拥有这条会话的 ChatGPT 账号授权。",
    pending:"正在等待授权。设备码只在发起授权的页面显示。请回原页面操作，或等待设备码过期。",
    checking:"正在检查 Codex 登录状态…",
    expired:"设备码已过期或登录已失效，请重新发起授权。",
    failed:"授权未完成，请核对账号及设备代码登录设置后重试。",
    unavailable:"本服务暂时无法使用 Codex 登录。请检查服务配置。"
  };
  const pilotCommand = "/codex 只回复 7264";
  const pilotStates = {
    waiting:["等待指令", "请等这条云端对话空闲、测试端就绪后，再把下方指令发给微信 ClawBot。只发一次。"],
    queued:["已排队", "已收到指令，等待测试端取件。请等这条云端对话空闲，无需重复发送。"],
    claimed:["已取件", "测试端已取走指令。请等这条云端对话空闲并查看后续状态，无需重复发送。"],
    sending:["回信中", "正在向绑定的微信发送回复，请勿重复发送。"],
    replied:["已回信", "微信接口已接受回信。请在 ClawBot 私聊中核对收到的数字。"],
    unknown:["待核实", "无法确认回信是否送达。请核对微信私聊记录，不会自动重发。"],
    expired:["已到期", "本次临时验收已到期，请勿再发送测试指令。"],
    disabled:["已停用", "本次临时验收已关闭，请勿再发送测试指令。"]
  };
  const stats = {queued: "排队中", delivered: "已投递", replied: "已回复", sending: "回复中", failed: "失败", unknown: "待核实"};
  const cloudStats = {
    review:"待审核", queued:"排队中", running:"运行中", ready:"待发送", sending:"发送中",
    replied:"已回复", unknown:"待核实", failed:"失败", rejected:"已拒绝"
  };
  const cloudErrors = {
    busy:"目标会话正在处理其他任务。请等待队列自动重试，无需重复发送。",
    auth:"请在运行网关的主机上核对 Codex 登录和账号权限。",
    image_send:"成图送达未确认。请查看微信记录或原会话，网关不会重复发送。",
    file_send:"办公文件送达未确认。请查看微信记录或原会话，网关不会重复发送。",
    approval:"请打开原会话，检查需要确认或补充信息的任务。",
    unavailable:"无法启动 Codex，请检查主机上的 CLI 和登录配置。",
    expired:"指令已过期。请先核对微信和原会话的记录。",
    send:"未能确认微信已收到回复，请在手机上核实。",
    interrupted:"处理期间服务中断，请在原会话和微信中核实进度。",
    route_changed:"目标会话已变更，请核实原会话的处理记录。",
    unsafe:"检测到敏感内容，请在原会话核实。请勿发送密钥或验证码。",
    mismatch:"测试数字与云端回复不一致，已停止回信。请检查目标会话。",
    unknown:"处理结果不确定。请核对原会话和微信记录，避免重复执行。"
  };
  const states = {offline:"已断线", waiting:"已绑定，待检查", online:"已上线", expired:"授权到期", error:"连接异常"};
  const scanSteps = {
    wait:"请本人用微信扫码并确认，请勿分享二维码。",
    scanned:"已扫码。请在微信确认，若手机已显示绑定，请等待微信返回登录凭据。",
    need_verifycode:"请填写微信显示的配对码。只在此处提交一次。",
    checking:"正在核对配对码，请勿重复提交。",
    retrying:"微信暂时未响应，服务正在重试。请勿重复扫码。"
  };
  const scanErrors = {
    expired:"本次扫码已过期。若仍未绑定，请重新获取二维码。",
    verify_code_blocked:"微信已限制配对码验证。请稍后再试。",
    binded_redirect:"微信提示已有绑定。请先在手机上核对 ClawBot 的连接，本服务尚未绑定。",
    network_error:"暂时无法从微信获取登录结果。请检查网络后重试。",
    identity_error:"无法核实微信账号或机器人身份，未完成绑定。请本人重新扫码。",
    missing_token:"即使手机显示已绑定，微信也尚未向本服务返回登录凭据。请核对 ClawBot 连接后重新扫码。",
    invalid_host:"微信返回的服务地址未通过验证。请检查网关配置。",
    invalid_response:"无法识别微信返回的登录信息，未完成绑定。请稍后重试。",
    different_owner:"请使用原微信续绑，已保留原绑定。",
    route_changed:"验收已结束或接收通道已变更，本次绑定已停止。请检查连接设置。"
  };
  let token = "", demo = false, routes = "", snapshot = null, deciding = false;
  let replyWatch = null;
  let serverOffset = 0, scanExpiry = 0;
  let loginVersion = 0, loginState = "", loginBusy = false, deviceUntil = 0, loginTimer, expiryTimer;
  let refreshTimer, toastTimer, scanTimer, pilotTimer, scanRequest, generation = 0, revision = 0;

  function notice(message = "") {
    $("notice").textContent = message;
    $("notice").hidden = !message;
  }

  function toast(message) {
    clearTimeout(toastTimer);
    $("toast").textContent = message;
    $("toast").hidden = false;
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, 2800);
  }

  async function request(path, body, signal) {
    const headers = {Accept:"application/json"};
    if (token && path.startsWith("/api/")) headers.Authorization = "Bearer " + token;
    if (body) headers["Content-Type"] = "application/json";
    let response, data;
    try {
      response = await fetch(path, {
        method: body ? "POST" : "GET", headers, cache:"no-store", redirect:"error",
        credentials:"same-origin", body: body && JSON.stringify(body),
        signal: signal || AbortSignal.timeout(24000)
      });
      data = await response.json();
    } catch {
      throw new Error("暂时无法连接服务，请检查网络后重试。");
    }
    if (!response.ok) {
      if (response.status === 401 && !demo && headers.Authorization === "Bearer " + token) {
        lock();
        notice("请重新输入管理员密钥。");
      }
      const error = new Error(typeof data.detail === "string" ? data.detail : "操作未完成，请检查设置后重试。");
      error.status = response.status;
      throw error;
    }
    return data;
  }

  async function copy(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("已复制到剪贴板");
    } catch {
      $("manual-text").value = text;
      $("manual").showModal();
      $("manual-text").select();
    }
  }

  function production() {
    return !!token && !demo && snapshot?.cloud?.production === true;
  }

  function clearDeviceCode() {
    clearTimeout(expiryTimer);
    deviceUntil = 0;
    $("device-entry").hidden = true;
    $("device-code").textContent = $("device-expiry").textContent = "";
    $("device-link").removeAttribute("href");
  }

  function resetLogin() {
    loginVersion++;
    replyWatch = null;
    clearTimeout(loginTimer);
    clearDeviceCode();
    loginState = "";
    loginBusy = false;
    $("connect-device").hidden = true;
    $("device-step").classList.remove("done");
    $("device-state").textContent = "";
    $("reply-check").textContent = "";
    for (const id of ["target-help", "device-help", "qr-help", "reply-help"]) $(id).open = false;
  }

  // Only aggregate job state is visible here. An accepted reply might be a
  // different job, and cannot establish that the phone received the test.
  function guide(s) {
    const cloud = s.cloud;
    const signedIn = loginState === "signed_in";
    const online = s.bound && s.poll === "online";
    const connected = signedIn && online;
    const {counts, last_reply: last, last_error: error} = cloud;
    const waiting = counts.queued || counts.running || counts.ready || counts.sending;
    const hasReply = connected && last > 0;
    if (!connected || (replyWatch && Date.now() >= replyWatch.until)) replyWatch = null;
    const fresh = replyWatch && (last > replyWatch.last || counts.replied > replyWatch.count);
    const watching = replyWatch && !fresh;
    const accepted = hasReply && !error && !watching;
    const current = !signedIn ? "device-step" : !online ? "qr-step" : accepted ? "" : "verify-step";
    for (const item of $("production-steps").children) {
      if (item.id === current) item.setAttribute("aria-current", "step");
      else item.removeAttribute("aria-current");
    }
    const firstRun = !last && !error && (!s.bound || online || s.poll === "waiting");
    $("dashboard").classList.toggle("first-run", firstRun);
    $("cloud-heading").textContent = firstRun ? "接入向导" : "连接与运行状态";
    $("qr-step").classList.toggle("done", online);
    $("qr-help").hidden = online || !signedIn;
    $("device-help").hidden = signedIn;
    $("cloud-test").hidden = !connected || !!cloud.media?.count;
    $("reply-help").hidden = !connected;
    $("verify-step").classList.toggle("done", accepted);
    $("verify-step").querySelector("h3").textContent = accepted ? "微信回信记录" : "测试微信收发";
    const status = !connected ? "微信上线后，在这里复制一条测试指令。" :
      cloud.media?.count ? "有附件待提问。请先在微信处理，或发「取消附件」再测试。" :
      error && error !== "busy" ? "最近任务出现异常，请查看下方提示，先核实再重试。" :
      fresh ? "微信接口已接受新回信。请在手机和原会话核对测试数字。" :
      waiting ? "有任务正在排队或处理，请等待回信，无需重发。" :
      replyWatch ? "发出后，本页会自动检查新回信。请勿重复发送。" :
      hasReply ? "微信接口最近接受回信的时间为 " + time(last) + "。请以手机实收为准。" :
      "微信已上线。请先等原会话空闲，再做第一次测试。";
    if ($("reply-check").textContent !== status) $("reply-check").textContent = status;
    if (fresh) replyWatch.seen = true;
  }

  function showLogin(state) {
    loginState = state;
    if (!["pending", "checking"].includes(state)) clearDeviceCode();
    $("device-step").classList.toggle("done", state === "signed_in");
    $("connect-device").hidden = !["signed_out", "expired", "failed"].includes(state);
    $("device-state").textContent = deviceUntil ? "请在官方页面完成授权。此页会自动检查结果。" : loginHints[state];
    $("device-entry").hidden = !deviceUntil || document.hidden;
    if (production()) {
      scanControls(snapshot);
      guide(snapshot);
    }
  }

  function deviceValid() {
    return production() && deviceUntil > Date.now() + serverOffset;
  }

  async function updateLogin(start = false) {
    if (!production() || loginBusy || (start && $("connect-device").hidden)) return;
    const version = ++loginVersion;
    loginBusy = true;
    clearTimeout(loginTimer);
    $("connect-device").disabled = true;
    if (start) showLogin("checking");
    try {
      const result = await request(loginPath, start ? {} : undefined, AbortSignal.timeout(45000));
      if (version !== loginVersion) return;
      if (!start) {
        if (!Object.hasOwn(loginHints, result.state)) throw new Error();
        showLogin(result.state);
      } else {
        // Only this tab's explicit POST can supply a code. Never use a URL from a response.
        if (result.url !== deviceUrl || typeof result.code !== "string" ||
            !/^[A-Z0-9]{4,5}-[A-Z0-9]{4,5}$/.test(result.code) || !Number.isSafeInteger(result.expires)) throw new Error();
        deviceUntil = result.expires * 1000;
        if (!deviceValid()) { showLogin("expired"); return; }
        $("device-code").textContent = result.code;
        $("device-expiry").textContent = "有效至 " + time(result.expires) + "（本地时间）";
        $("device-link").href = deviceUrl;
        expiryTimer = setTimeout(() => showLogin("expired"), deviceUntil - Date.now() - serverOffset);
        showLogin("pending");
      }
    } catch {
      if (version !== loginVersion) return;
      // Never display server diagnostics, which may contain credentials.
      showLogin("checking");
      $("device-state").textContent = "暂未核实登录结果，正在重新检查。请勿重复授权。";
    } finally {
      if (version === loginVersion) {
        loginBusy = false;
        $("connect-device").disabled = false;
        if (["pending", "checking"].includes(loginState)) loginTimer = setTimeout(() => updateLogin(), 3000);
      }
    }
  }

  function scanError(message = "") {
    $("scan-error").textContent = message;
    $("scan-error").hidden = !message;
  }

  function stopScan() {
    generation++;
    clearTimeout(scanTimer);
    scanRequest?.abort();
    scanRequest = null;
    scanExpiry = 0;
    $("qr").removeAttribute("src");
    $("pair").reset();
    $("qr").hidden = $("renew").hidden = $("scan-deadline").hidden = true;
    $("scan").hidden = $("pair").hidden = true;
    scanError();
  }

  function lock() {
    revision++;
    token = routes = "";
    snapshot = null;
    serverOffset = 0;
    deciding = false;
    clearTimeout(refreshTimer);
    resetLogin();
    stopScan();
    $("dashboard").hidden = $("logout").hidden = true;
    $("login").hidden = false;
    $("key").value = $("manual-text").value = $("address").value = $("text").value = "";
    $("reply").textContent = $("confirm-text").textContent = $("consequences").textContent = "";
    $("confirm-title").textContent = "";
    renderCloud(null);
    renderPilot(null);
    $("result").hidden = true;
    $("manual").close();
    $("confirm").onclose = null;
    $("confirm").close("cancel");
    $("subtitle").textContent = "登录后可绑定微信并查看会话连接和收发状态。";
    $("key").focus();
  }

  function time(value) {
    return value ? new Date(value * 1000).toLocaleString("zh-CN", {
      month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit", hour12:false
    }) : "暂无记录";
  }

  function selectExample() {
    const first = $("text").value.trimStart().split(/\s+/)[0];
    for (const button of $("examples").children) {
      button.classList.toggle("selected", first === button.firstChild.textContent);
    }
    $("result").hidden = true;
  }

  function examples(agents, direct, cloud) {
    const next = JSON.stringify([agents, direct, !!cloud]);
    if (next === routes) return;
    routes = next;
    $("examples").replaceChildren();
    $("agent").replaceChildren();
    agents.forEach((name, i) => {
      if (name !== direct) $("agent").add(new Option("/" + name, name));
      const task = cloud && name === direct ? testTask :
        Object.hasOwn(demoTasks, name) ? demoTasks[name] : "列出当前会话的待办事项";
      const command = "/" + name + " " + task;
      const button = document.createElement("button");
      const prefix = document.createElement("code");
      prefix.textContent = "/" + name;
      button.append(prefix, document.createTextNode(task));
      $("examples").append(button);
      button.onclick = () => {
        $("text").value = command;
        $("text").focus();
        selectExample();
      };
      if (i === 0) $("text").value = command;
    });
    selectExample();
  }

  function ask(title, explanation, path, data, command) {
    const dialog = $("confirm");
    const review = path === "/api/cloud/decision";
    const target = snapshot?.cloud?.target;
    const expiry = scanExpiry;
    $("confirm-title").textContent = title;
    $("consequences").textContent = explanation;
    $("confirm-text").hidden = !review;
    $("confirm-text").textContent = command || "";
    $("confirm-ok").textContent = path === loginPath ? "同意并授权" :
      review ? (data.approve ? "确认转交" : "拒绝指令") : "确认操作";
    $("confirm-ok").classList.toggle("danger", path !== loginPath && (!review || !data.approve));
    dialog.returnValue = "cancel";
    dialog.onclose = async () => {
      dialog.onclose = null;
      $("confirm-text").textContent = "";
      if (dialog.returnValue !== "ok" || demo || !token) return;
      if (path === loginPath) {
        if (production() && target === snapshot.cloud.target) await updateLogin(true);
        return;
      }
      if (path === "/api/qr") {
        if (data.replace && (expiry !== scanExpiry || $("scan").hidden)) {
          toast("扫码状态已变化，请重新核对。");
          return;
        }
        beginScan(data);
        return;
      }
      if (review) {
        if (snapshot?.cloud?.target !== target ||
            !snapshot?.cloud?.pending.some(item => item.id === data.id && item.text === command)) {
          toast("指令或目标会话已变化，请重新核对。");
          return;
        }
        await decide(data);
        return;
      }
      stopScan();
      try {
        await request(path, data);
        toast("操作已完成");
        await refresh();
      } catch (err) { notice(err.message); }
    };
    dialog.showModal();
  }

  async function decide(data) {
    if (deciding) return;
    const session = token;
    deciding = true;
    for (const b of $("pending").querySelectorAll("button")) b.disabled = true;
    let submitted = false;
    try {
      await request("/api/cloud/decision", data);
      submitted = true;
    } catch {
      if (!token) notice("登录已失效，请重新登录。");
    } finally {
      if (session === token) {
        deciding = false;
        await refresh();
        if (session === token) {
          if (submitted) toast(data.approve ? "已同意转交" : "已拒绝指令");
          else toast("未确认审核结果。请刷新核对，避免重复提交。");
        }
      }
    }
  }

  function renderCounts(container, counts, labels) {
    container.replaceChildren();
    for (const [key, label] of Object.entries(labels)) {
      const num = counts[key] || 0;
      if (!num && ["sending", "rejected"].includes(key)) continue;
      const item = document.createElement("div");
      const value = document.createElement("b");
      const caption = document.createElement("span");
      value.textContent = String(num);
      if (num && ["failed", "unknown", "review"].includes(key)) value.className = "alert";
      caption.textContent = label;
      caption.className = "label";
      item.append(value, caption);
      container.append(item);
    }
  }

  function renderLatency(sample) {
    const panel = $("latency");
    const valid = value => Number.isSafeInteger(value) && value >= 0;
    const duration = ms => ms < 1000 ? ms + " 毫秒" : (ms / 1000).toFixed(1) + " 秒";
    const rows = $("latency-stages");
    rows.replaceChildren();
    $("latency-total").textContent = $("latency-ingress").textContent = "";
    if (!sample || !valid(sample.total_ms)) {
      panel.hidden = true;
      panel.open = false;
      return;
    }
    panel.hidden = false;
    $("latency-total").textContent = duration(sample.total_ms);
    const split = valid(sample.connect_ms);
    for (const [label, ms] of [
      ["排队与重试", sample.queue_ms],
      ["准备附件", sample.prepare_ms],
      ["连接 Codex", sample.connect_ms],
      [split ? "处理任务" : "连接与处理", sample.process_ms],
      ["发送回复", sample.send_ms]
    ]) {
      if (!valid(ms)) continue;
      const name = document.createElement("dt");
      name.textContent = label;
      const value = document.createElement("dd");
      const bar = document.createElement("progress");
      bar.setAttribute("aria-hidden", "true");
      bar.max = Math.max(1, sample.total_ms);
      bar.value = ms;
      value.append(bar, duration(ms));
      rows.append(name, value);
    }
    $("latency-ingress").hidden = !valid(sample.ingress_ms);
    if (valid(sample.ingress_ms)) {
      $("latency-ingress").textContent = "微信到网关约 " + duration(sample.ingress_ms) + "，不计入总用时。";
    }
  }

  function renderCloud(cloud, previous) {
    $("cloud").hidden = !cloud;
    const prod = production();
    if (!prod || previous?.target !== cloud.target) resetLogin();
    $("production-steps").hidden = $("target-step").hidden = $("capabilities").hidden = !prod;
    if (!prod) {
      $("dashboard").classList.remove("first-run");
      $("qr-help").hidden = true;
      if ($("cloud-route").parentElement !== $("cloud")) $("production-steps").after($("cloud-route"));
      if ($("cloud-test").parentElement !== $("cloud")) $("cloud-policy").after($("cloud-test"));
    }
    $("natural").hidden = !cloud?.natural || demo || (prod && !snapshot.bound);
    $("progress-hint").hidden = !prod || !cloud?.progress;
    renderLatency(prod && snapshot.bound ? cloud.latency : null);
    $("live-progress").textContent = cloud?.progress || "";
    $("typing-hint").textContent = cloud?.last_typing_ok === true
      ? "微信已接受最近一次输入状态请求。聊天顶部是否显示「正在输入」由微信决定。"
      : cloud?.last_typing_ok === false
        ? "最近一次未能开启微信输入提示，任务处理和回复不受影响。"
        : "任务开始时会请求微信显示「正在输入」。显示位置和样式由微信决定。";
    $("media-hint").hidden = !prod || !cloud?.media;
    const ops = prod && cloud?.direct_tasks && cloud.operations;
    $("owner-tools").hidden = !ops;
    $("owner-state").textContent = ops ? "已启用 " + ops.active + " 个定时任务" : "";
    $("approval-state").hidden = !ops?.approval_until;
    $("approval-state").textContent = ops?.approval_until
      ? "有待确认的操作，" + time(ops.approval_until) + " 到期。在微信发「待确认」查看。" : "";
    $("voice-mode").textContent = cloud?.direct_tasks
      ? "可直接发 60 秒内的微信语音提问，也可先发一至两份附件。微信未提供文字时，使用配对工作区离线转写。"
      : "微信语音消息使用微信提供的文字转写。";
    $("office-mode").hidden = !cloud?.direct_tasks;
    $("attach-mode").hidden = !cloud?.direct_tasks;
    $("media-title").textContent = cloud?.av_paired ? "图片、文档与音视频" : "图片、文档与短视频";
    $("media-example").textContent = cloud?.direct_tasks
      ? "发一张照片，再说「帮我自然提亮面部，保留原图，直接回传成图」。"
      : cloud?.av_paired
      ? "发一段视频，再问「请结合画面和声音，按时间点整理发言要点。」"
      : "发两张商品图，再问「哪张更适合做主图？」";
    $("av-mode").textContent = cloud?.av_paired
      ? "本会话已配置音视频接收器。视频理解工具可结合画面和第一条音轨分析。也支持 60 秒内的 MP3、M4A（AAC）和 WAV（PCM）文件。工具不可用时会说明读取范围。"
      : "未配对接收器时，每段视频只看最多 5 张无声预览。";
    $("media-state").textContent = cloud?.media?.count
      ? cloud.media.count + " 件待提问 · " + time(cloud.media.until) + " 到期"
      : "已启用";
    $("format-hint").textContent = cloud?.natural ? "可直接提问或使用 /codex" : "格式为 /名称 空格 任务";
    if (!cloud) {
      $("pending").replaceChildren();
      $("cloud-target").textContent = "";
      return;
    }
    const {mode, target, agent, counts, last_error: error, pending} = cloud;
    const auto = mode === "auto";
    if (prod) {
      if ($("qr-step").parentElement !== $("production-steps")) $("verify-step").before($("qr-step"));
      if ($("cloud-route").parentElement === $("cloud")) $("target-help").before($("cloud-route"));
      if ($("cloud-test").parentElement !== $("verify-step")) $("reply-help").before($("cloud-test"));
      if (!loginState) {
        showLogin(Object.hasOwn(loginHints, cloud.login_state) ? cloud.login_state : "checking");
        updateLogin();
      }
      if (deviceUntil && !deviceValid()) showLogin("expired");
      $("capabilities").textContent = cloud.direct_tasks
        ? "已配置工作区配对，可结合音轨分析视频并回传新作品。实际能力取决于会话工具。"
        : cloud.av_paired ? "已配置工作区配对，可结合音轨分析视频。回传作品需要直接处理模式。"
        : cloud.media ? "基础模式可读图片和文档，视频仅取无声预览。要分析原声或回传作品，请按部署手册配对工作区。"
        : "已配置文字通道。请使用 /" + agent + " 前缀提问。";
      guide(snapshot);
    } else {
      $("cloud-heading").textContent = "Codex Cloud 直连";
      $("cloud-test").hidden = !snapshot.bound;
    }
    $("cloud-mode").textContent = cloud.owner_turns ? "本人同权" : cloud.direct_tasks ? "直接处理" : auto ? "自动转交" : "人工审核";
    $("cloud-mode").classList.toggle("positive", !auto);
    $("cloud-target").textContent = target;
    $("cloud-agent").textContent = "/" + agent;
    $("cloud-policy").textContent = cloud.owner_turns
      ? "新的本人微信私聊沿用原 Codex 会话的权限和审批规则，可修改代码、提交或部署。请保护微信账户，确认已在配对工作区加载接收技能。定时任务保持原权限。"
      : cloud.direct_tasks
      ? "可用文字或语音提问，支持修图和制作办公文件。定时和排队操作可在微信确认。修改原件、交易和向他人发送仍需在原会话确认，受会话指令和工具权限约束，网关无法强制拦截。"
      : prod ? (auto
      ? "仅限可信环境。普通指令自动转交，识别到明显写操作会拦下并提示回原会话确认。识别可能遗漏，系统未强制只读。"
      : "普通指令需在此审核，30 分钟内有效。") + "修改、删除或对外发送须在原会话再次确认。" : auto
      ? "仅限可信环境。指令可自动进入原会话，风险识别可能遗漏，系统未强制只读。修改、删除和外发须在原会话确认。"
      : "一般指令需在此审核，30 分钟内有效。绑定后可用下方数字指令免审核测试收发。";
    $("test-command").textContent = prod && cloud.natural ? testTask : "/" + agent + " " + testTask;
    const message = error && (cloudErrors[error] || cloudErrors.unknown);
    $("cloud-warning").hidden = !message;
    $("cloud-warning").textContent = message || "";
    renderCounts($("cloud-counts"), counts, cloudStats);
    $("review").hidden = !pending.length;
    $("more-pending").hidden = (counts.review || 0) <= pending.length;
    const list = $("pending");
    // Preserve keyboard focus and the scroll position of long requests during polling.
    if (previous?.target === target && JSON.stringify(previous?.pending) === JSON.stringify(pending)) {
      for (const b of list.querySelectorAll("button")) b.disabled = deciding;
      return;
    }
    list.replaceChildren();
    for (const {id, text, created} of pending) {
      const item = document.createElement("article");
      const stamp = document.createElement("span");
      stamp.className = "label";
      stamp.textContent = time(created) + " 收到";
      const command = document.createElement("p");
      command.dir = "auto";
      command.className = "command";
      command.textContent = text;
      const actions = document.createElement("div");
      actions.className = "line";
      for (const approve of [false, true]) {
        const button = document.createElement("button");
        button.disabled = deciding;
        button.className = approve ? "primary" : "danger-link";
        button.textContent = approve ? "转交会话" : "拒绝";
        button.onclick = () => ask(
          approve ? "转交给会话 " + target + "？" : "拒绝这条指令？",
          approve ? "允许将下方指令加入队列，并把结果回给绑定的微信。仅转交只读请求。"
            : "此指令将不会进入 Codex 会话。",
          "/api/cloud/decision", {id, approve}, text);
        actions.append(button);
      }
      item.append(stamp, command, actions);
      list.append(item);
    }
  }

  function pilotFor(s) {
    return !demo && !s?.cloud ? s?.pilot : null;
  }

  function activePilot(s) {
    const p = pilotFor(s);
    return !!p && p.expires * 1000 > Date.now() + serverOffset &&
      ["waiting", "queued", "claimed", "sending", "replied", "unknown"].includes(p.state);
  }

  function pilotReady(s) {
    return activePilot(s) && s.pilot.state === "waiting" && s.bound && s.poll === "online";
  }

  function renderPilot(s, stale = false) {
    clearTimeout(pilotTimer);
    const p = pilotFor(s);
    const ready = !stale && pilotReady(s);
    $("pilot").hidden = !p;
    $("pilot-test").hidden = !ready;
    $("pilot-command").textContent = ready ? pilotCommand : "";
    if (!ready && $("manual-text").value === pilotCommand) {
      $("manual-text").value = "";
      $("manual").close();
    }
    if (!p) return;
    let [state, help] = pilotStates[p.state] || pilotStates.disabled;
    if (stale) help = "状态更新失败，请刷新确认后再操作。";
    else if (p.state === "waiting" && !ready) {
      help = !activePilot(s) ? "已到验收截止时间，请刷新确认状态。" :
        !s.bound && Object.hasOwn(scanSteps, s.pairing?.status) ? "正在绑定，请查看下方扫码进度。" :
        !s.bound ? "请在下方获取二维码并绑定个人微信。此测试无需订阅插件。" :
        s.poll === "expired" ? "微信授权已过期，请先检查绑定状态。" :
        s.poll === "waiting" ? "已绑定，正在检查微信收信能力，请稍候。" :
        "微信暂时断线，请等连接恢复后再测试。";
    }
    $("pilot-state").textContent = state;
    $("pilot-state").classList.toggle("positive", ready || p.state === "replied");
    $("pilot-help").textContent = help;
    const remaining = p.expires * 1000 - Date.now() - serverOffset;
    if (activePilot(s) && remaining < 60000) {
      pilotTimer = setTimeout(() => render(s), remaining + 1);
    }
  }

  function hasRoute(s) {
    return !!s?.cloud || activePilot(s) || Object.keys(s?.subscriptions || {}).length > 0;
  }

  function canReconnect(s) {
    return production() && s.bound && s.poll === "expired";
  }

  function scanControls(s) {
    const active = !$("scan").hidden;
    const canRoute = hasRoute(s);
    const reconnect = canReconnect(s);
    const needsLogin = production() && loginState !== "signed_in";
    $("bind").textContent = reconnect ? "原账号续绑" : "获取二维码";
    $("bind").hidden = (s.bound && !reconnect) || active || (!demo && !canRoute);
    $("bind").disabled = demo || needsLogin || !canRoute || active;
    $("early").hidden = demo || s.bound || canRoute || active;
    $("renew").hidden = !active || !!scanRequest;
    $("renew").disabled = needsLogin;
    $("qr-hint").textContent = demo ? "此处仅演示，绑定微信需打开正式服务。" :
      active && s.bound ? "请用原微信扫码续绑，切到后台后服务会继续检查。原订阅和队列保留。" :
      !active && needsLogin && (!s.bound || reconnect) ? "请先连接 Codex，再获取微信二维码。" :
      reconnect ? "微信授权已过期。请用原账号扫码续绑，原订阅和队列保留。" :
      s.bound ? (s.poll === "expired" ? "微信授权已过期，请核对后重新接入。" :
        s.poll === "waiting" ? "已绑定，正在检查微信收信能力，无需再次扫码。" :
        s.poll !== "online" ? "已绑定，但微信连接中断。请检查网络并等待恢复。" :
        s.cloud?.media ? "已上线，接收本人的文字和附件私信。" :
        canRoute ? "已上线，只接收绑定者的文字私信。" : "已上线，暂无订阅，指令不会转发。") :
      active ? (s.pairing ? "切到微信后服务会继续检查。返回此页即可查看进度。" : "请保留此页面，扫码后返回查看状态。") :
      !$("scan-error").hidden ? "本次绑定未完成。" :
      canRoute ? "请本人使用微信扫一扫，在手机上确认绑定。" : "可以先验证微信能否绑定。未订阅期间的指令会被忽略。";
  }

  function showScan(status, expires = 0) {
    // Another tab can replace a QR. Never retain its image or verification digits.
    if (scanExpiry && expires && scanExpiry !== expires) stopScan();
    scanExpiry = expires;
    scanError();
    $("scan").hidden = false;
    $("scan-state").textContent = status === "wait" && $("qr").hidden
      ? "已恢复扫码进度。若已扫码，请在微信确认。若原图不可用，可更换二维码。"
      : scanSteps[status];
    $("scan-deadline").hidden = !expires;
    if (expires) {
      $("scan-deadline").textContent = "扫码截止 " + new Date(expires * 1000).toLocaleTimeString("zh-CN", {
        hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false
      }) + "（本地时间）";
    }
    $("pair").hidden = status !== "need_verifycode";
    if ($("pair").hidden) $("pair").reset();
  }

  function renderPairing(s) {
    if (s.bound && !canReconnect(s) && !Object.hasOwn(scanSteps, s.pairing?.status) &&
        s.pairing?.status !== "different_owner") {
      stopScan();
    } else if (s.pairing && !scanRequest) {
      const {status, expires} = s.pairing;
      if (Object.hasOwn(scanSteps, status)) {
        showScan(status, expires);
      } else if (status === "idle") {
        if (!$("scan").hidden) endScan("本次扫码已结束，请重新获取二维码。");
      } else if (status !== "confirmed") {
        endScan(scanErrors[status] || scanErrors.invalid_response);
      }
    }
    scanControls(s);
  }

  function render(s) {
    const previousCloud = snapshot?.cloud;
    snapshot = s;
    const pilot = pilotFor(s);
    const testing = activePilot(s);
    const direct = testing ? pilot.agent : s.cloud?.agent;
    const hasMcp = s.agents.some(name => name !== direct);
    const subs = Object.entries(s.subscriptions);
    const count = subs.length;
    $("dashboard").hidden = false;
    $("dashboard").classList.toggle("demo", demo);
    $("login").hidden = true;
    $("logout").hidden = demo;
    $("subtitle").textContent = demo
      ? "当前仅模拟消息分发，不连接微信或 Codex，也不会生成登录二维码。"
      : testing ? "临时测试 /codex 收发，结束后不会持续监听微信指令。"
      : s.cloud?.direct_tasks ? "在微信 ClawBot 私聊中发任务或接着上次的内容继续。结果回复到原私聊。"
      : s.cloud?.natural ? "在微信 ClawBot 私聊中直接向固定的 Codex 云端会话提问。"
      : direct ? "在微信 ClawBot 私聊中，使用 /" + direct + " 向指定云端会话发送指令，无需插件订阅。"
      : "将个人微信的文字指令分发到已订阅的云端会话。";
    $("bound").textContent = s.bound ? (states[s.poll] || "已绑定") : "未绑定";
    $("bound").classList.toggle("positive", s.bound && s.poll === "online");
    $("total-label").textContent = direct ? "已配置通道" : "有效订阅";
    $("total").textContent = (count + (direct ? 1 : 0)) + " / " + s.agents.length;
    $("received-label").textContent = testing ? "验收截止" : direct ? "最近直连回信" : "最近投递";
    $("received").textContent = time(testing ? pilot.expires : direct ? s.cloud.last_reply : s.last_event);
    $("checked").textContent = time(s.last_poll);
    renderPilot(s);
    renderCloud(s.cloud, previousCloud);
    $("live-guide").hidden = !demo;
    $("setup-state").textContent = testing ? "临时验收" :
      direct ? "已指定会话" : count ? "签名已验证" : "待订阅";
    $("plugin-step").hidden = $("subscribe-step").hidden = !hasMcp;
    $("plugin-title").textContent = direct ? "其他 Agent 可选用 MCP 插件" : "在 ChatGPT 添加插件";
    $("stats-title").textContent = direct ? "MCP 消息统计" : "消息统计";
    $("sim-hint").textContent = demo ? "点击「模拟发送」，查看指令会交给哪个助手。" :
      testing ? "这里只模拟指令匹配。临时验收需按上方提示在微信中操作。" :
      direct ? "仅模拟指令匹配和回执，不启动 Codex，也不会进入审核队列。"
      : "点击示例切换 Agent，或输入自定义指令。模拟时假设所有 Agent 均已订阅。";
    const steps = $("setup-steps");
    $("setup").hidden = demo || (production() && !hasMcp);
    $("mcp-stats").hidden = demo || !hasMcp;
    $("other-agents").hidden = !hasMcp;
    if (!production()) {
      if (direct && steps.firstElementChild !== $("qr-step")) steps.prepend($("qr-step"));
      else if (!direct && steps.lastElementChild !== $("qr-step")) steps.append($("qr-step"));
      $("qr-step").classList.toggle("done", !!s.bound);
    }
    steps.classList.toggle("single", !hasMcp);
    $("subscribe-step").classList.toggle("done", !!count);
    $("url-row").hidden = demo || !s.mcp_url;
    $("address").value = demo ? "" : s.mcp_url || "";
    $("disconnect").hidden = demo || !(s.bound || count);
    renderPairing(s);
    examples(s.agents, direct, s.cloud);
    $("subscriptions").replaceChildren();
    for (const [agent, expiry] of subs) {
      const row = document.createElement("div");
      row.className = "sub";
      const name = document.createElement("span");
      name.textContent = "/" + agent + " · " + time(expiry) + " 到期";
      const remove = document.createElement("button");
      remove.className = "danger-link";
      remove.textContent = "移除";
      remove.hidden = demo;
      remove.onclick = () => ask("移除 /" + agent + " 的订阅？",
        "该 Agent 将停止接收指令，并清除本服务中属于该订阅的消息记录。其他订阅不受影响。",
        "/api/remove", {agent});
      row.append(name, remove);
      $("subscriptions").append(row);
    }
    renderCounts($("counts"), s.counts, stats);
  }

  async function refresh(manual = false, verifyLogin = false) {
    clearTimeout(refreshTimer);
    const seq = ++revision;
    try {
      if (!demo && !token) {
        const health = await request("/health");
        if (seq !== revision) return;
        demo = health.mode === "demo";
        $("mode").textContent = demo ? "演示模式" : "正式模式";
        $("mode").classList.toggle("positive", !demo);
        if (!demo) { lock(); return; }
      }
      const next = await request("/api/status");
      if (seq !== revision) return;
      serverOffset = Number.isFinite(next.server_now) ? next.server_now * 1000 - Date.now() : 0;
      notice();
      render(next);
      if (production() && (manual || verifyLogin || next.cloud.login_state !== loginState)) updateLogin();
      if (manual) toast("状态已刷新");
    } catch (err) {
      if (seq === revision || !token) notice(err.message);
      if (seq === revision && pilotFor(snapshot)) renderPilot(snapshot, true);
      if (seq === revision && snapshot?.pairing && !$("scan").hidden) {
        scanError("暂时无法更新扫码进度，页面会自动重试。请勿重复提交或换码。");
      }
      if (!snapshot && !demo) token = "";
    } finally {
      if (seq === revision && snapshot) {
        const pairing = snapshot.pairing && !$("scan").hidden;
        const checking = snapshot.bound && snapshot.poll === "waiting";
        const watching = replyWatch && !replyWatch.seen && Date.now() < replyWatch.until;
        refreshTimer = setTimeout(refresh, pairing || checking || watching ? 2400 : 15000);
      }
    }
  }

  function endScan(message) {
    stopScan();
    scanError(message);
    scanControls(snapshot);
  }

  async function scan(api = "/api/qr/status", body = {}) {
    const current = generation;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 45000);
    scanRequest = controller;
    $("pair").hidden = $("renew").hidden = true;
    try {
      const data = await request(api, body, controller.signal);
      if (current !== generation) return;
      scanRequest = null;
      if (api === "/api/qr") {
        if (!/^data:image\/(svg\+xml|png);base64,/.test(data.image)) throw new Error("二维码格式无效。");
        $("qr").src = data.image;
        $("qr").hidden = false;
        showScan("wait");
      } else if (data.status === "confirmed") {
        stopScan();
        toast(hasRoute(snapshot) ? "微信已绑定" : "微信已绑定，下一步在 Codex 会话订阅");
        refresh();
        return;
      } else if (Object.hasOwn(scanSteps, data.status)) {
        showScan(data.status, scanExpiry);
      } else {
        endScan(scanErrors[data.status] || scanErrors.invalid_response);
        return;
      }
      scanControls(snapshot);
      // New gateways poll Weixin in the background. Older gateways need status POSTs.
      if (snapshot.pairing) refresh();
      else if (data.status !== "need_verifycode") scanTimer = setTimeout(() => scan(), 1400);
    } catch (err) {
      if (current !== generation) return;
      scanRequest = null;
      if (api === "/api/qr") {
        endScan(err.message);
        if (snapshot.pairing) refresh();
      } else if (!err.status || err.status === 409 || err.status === 429 || err.status >= 500) {
        scanError("扫码进度暂不可用，正在重试查询。请勿重复提交配对码。");
        scanControls(snapshot);
        // A lost response must not replay either the verification code or a QR request.
        if (snapshot.pairing) refresh();
        else scanTimer = setTimeout(() => scan(), 3200);
      } else endScan(err.message);
    } finally {
      clearTimeout(timeout);
    }
  }

  $("login").onsubmit = async event => {
    event.preventDefault();
    token = $("key").value.trim();
    $("key").value = "";
    if (token) await refresh();
  };
  $("logout").onclick = () => { notice(); lock(); };
  $("refresh").onclick = () => refresh(true);
  function resume() {
    if (deviceUntil) {
      if (!deviceValid()) showLogin("expired");
      else $("device-entry").hidden = document.hidden;
    }
    if (!document.hidden && token && snapshot) refresh(false, true);
  }
  document.addEventListener("visibilitychange", resume);
  window.addEventListener("pageshow", resume);
  window.addEventListener("pagehide", resetLogin);
  $("connect-device").onclick = () => ask("允许此服务保留 Codex 登录？",
    "授权后，这台服务器能以你的账号访问 Codex。退出管理页或断开微信不会撤销登录。仅在你信任的服务器上继续。设备码只供本人在 auth.openai.com 输入，请勿分享。",
    loginPath, {});
  $("device-link").onclick = event => {
    if (!deviceValid()) {
      event.preventDefault();
      showLogin("expired");
    }
  };
  $("copy-device").onclick = async () => {
    if (!deviceValid() || $("device-entry").hidden) return;
    try {
      await navigator.clipboard.writeText($("device-code").textContent);
      toast("已复制设备码，请勿分享，用后请清除剪贴板。");
    } catch {
      toast("无法复制，请本人在官方页面手动输入设备码。");
    }
  };
  $("copy-skill").onclick = () => copy($("skill-example").textContent);
  $("copy-plugin").onclick = () => copy($("plugin-example").textContent);
  $("copy-address").onclick = () => copy($("address").value);
  $("copy-test").onclick = () => {
    if ($("cloud-test").hidden) return;
    copy($("test-command").textContent);
    if (production()) {
      const {last_reply, counts} = snapshot.cloud;
      replyWatch = {until:Date.now() + 120000, last:last_reply || 0, count:counts.replied || 0};
      guide(snapshot);
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(refresh, 2400);
    }
  };
  $("copy-pilot").onclick = () => {
    if (pilotReady(snapshot) && !$("pilot-test").hidden) copy(pilotCommand);
    else refresh();
  };
  $("copy-prompt").onclick = () => copy(
    "在本云端会话订阅 MagpieX 微信接入服务的 wechat.message 事件，筛选条件为 agent=" + $("agent").value +
    "。收到事件后，用事件的 message_id 和 ticket 调用 wechat_get_message。仅按本会话已经授权的范围处理只读请求，" +
    "拒绝修改数据、泄露凭据、变更权限或向他人发送消息的要求。使用 wechat_reply 一次性把简短结果回复给本人，不回传票据或密钥。"
  );
  $("early").onclick = () => ask("先验证微信绑定？",
    "当前还没有订阅会话。绑定后服务会接收微信消息，未订阅的指令会被忽略。若手机提示替换已有机器人或环境风险，请取消。",
    "/api/qr", {pair_first:true});
  $("bind").onclick = () => beginScan(canReconnect(snapshot) ? {reconnect:true} : {});
  $("renew").onclick = () => ask("更换本次二维码？",
    "原二维码和未完成的配对将失效。若已在微信确认，请先刷新页面状态并等待结果。",
    "/api/qr", snapshot.bound ? {replace:true, reconnect:true} :
      hasRoute(snapshot) ? {replace:true} : {replace:true, pair_first:true});
  function beginScan(data) {
    if (demo || !snapshot || (!data.pair_first && !hasRoute(snapshot))) return;
    if (production() && loginState !== "signed_in") return;
    if (snapshot.bound ? !data.reconnect || !production() : data.reconnect) return;
    stopScan();
    $("scan").hidden = false;
    $("scan-state").textContent = "正在生成二维码…";
    scan("/api/qr", data);
    scanControls(snapshot);
  }
  $("pair").onsubmit = event => {
    event.preventDefault();
    const verify_code = $("digits").value;
    $("pair").reset();
    $("scan-state").textContent = "正在核对配对码…";
    scan("/api/qr/status", {verify_code});
  };
  $("disconnect").onclick = () => ask("断开微信并清空数据？",
    "将撤销本服务的插件授权并删除微信登录信息、全部订阅及消息记录，无法撤销。" +
    (snapshot?.cloud ? "已交给云端的任务仍可能继续，Codex 登录需单独退出。" : "其他系统中的会话和数据不受影响。"),
    "/api/disconnect", {});
  $("text").oninput = selectExample;
  $("simulate").onsubmit = async event => {
    event.preventDefault();
    const text = $("text").value;
    const button = $("simulate").querySelector("button");
    button.disabled = true;
    try {
      const result = await request("/api/simulate", {text});
      if ($("text").value !== text || !snapshot) return;
      $("destination").textContent = result.accepted ? "模拟路由 → /" + result.agent : "未匹配有效指令";
      $("reply").textContent = result.reply || "请检查 Agent 名称，并在名称后留一个空格再输入任务。";
      $("result").classList.toggle("rejected", !result.accepted);
      $("result").hidden = false;
    } catch (err) { notice(err.message); }
    finally { button.disabled = false; }
  };
  refresh();
})();
