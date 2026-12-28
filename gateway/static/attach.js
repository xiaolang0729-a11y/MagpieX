"use strict";

const form = document.getElementById("transfer");
const fileInput = document.getElementById("file");
const picker = document.getElementById("picker");
const code = document.getElementById("code");
const submit = form.querySelector("button");
const error = document.getElementById("error");
const upload = document.getElementById("upload");
const progress = upload.querySelector("progress");
const statusText = upload.querySelector("span");
const success = document.getElementById("success");
const documentMiB = 100;
const maxSize = documentMiB * 1024 * 1024;
const tooLarge = `文件超过 ${documentMiB} MiB，请压缩或拆分后再上传。`;
const unsupported = "请选择 PDF、DOC/DOCX、XLS/XLSX、PPT/PPTX、CSV 或 TXT 文件。";
const uncertain = "未能确认上传结果。请回微信发「进度」查看是否有待提问的附件。";
const notices = {
  403: "补传码无效或已过期。请核对数字，或回微信发「补传文件」获取新码。",
  408: "上传超时。请检查网络，回微信发「补传文件」后重试。",
  409: "已有文件正在上传或等待提问。请回微信发「进度」查看，或发「取消附件」后重试。",
  413: tooLarge,
  415: unsupported,
  429: "网关正在处理另一份附件。请稍后用有效的补传码重试。",
};

let selected;
let active;

function select(files) {
  if (active || !files.length) return;
  const file = files[0];
  const ext = /\.(pdf|docx?|xlsx?|pptx?|csv|txt)$/i.exec(file.name);
  if (files.length !== 1) error.textContent = "一次只能上传 1 个文件，请重新选择。";
  else if (!ext) error.textContent = unsupported;
  else if (!file.size) error.textContent = "文件为空，请重新选择。";
  else if (file.size > maxSize) error.textContent = tooLarge;
  else error.textContent = "";

  selected = error.textContent ? null : {file, format: ext[1].toLowerCase()};
  document.getElementById("choose").textContent = selected ? "更换文件" : "选择文件";
  const name = document.getElementById("name");
  name.hidden = !selected;
  name.textContent = selected ? file.name.replace(/[\u202a-\u202e\u2066-\u2069]/g, "") : "";
  const formats = document.getElementById("formats");
  if (selected) {
    const mib = file.size / 1024 / 1024;
    formats.textContent = mib < 1 ? Math.ceil(file.size / 1024) + " KiB" : mib.toFixed(2) + " MiB";
  } else {
    formats.textContent = `PDF、DOC/DOCX、XLS/XLSX、PPT/PPTX、CSV 或 TXT · 最大 ${documentMiB} MiB`;
  }
}

fileInput.addEventListener("change", () => select(fileInput.files));
document.addEventListener("dragover", event => event.preventDefault());
picker.addEventListener("dragover", () => picker.classList.add("dragging"));
picker.addEventListener("dragleave", () => picker.classList.remove("dragging"));
document.addEventListener("drop", event => {
  event.preventDefault();
  picker.classList.remove("dragging");
  if (picker.contains(event.target)) select(event.dataTransfer.files);
});

function busy(value) {
  submit.disabled = code.disabled = fileInput.disabled = value;
  submit.textContent = value ? "上传中…" : "上传文件";
  upload.hidden = !value;
}

form.addEventListener("submit", event => {
  event.preventDefault();
  if (active || form.hidden) return;
  if (!selected) {
    error.textContent = "请先选择一个文件。";
    fileInput.focus();
    return;
  }
  const digits = code.value.trim();
  if (!/^[0-9]{10}$/.test(digits)) {
    error.textContent = "请输入微信私聊中的 10 位数字补传码。";
    code.focus();
    return;
  }

  error.textContent = "";
  busy(true);
  progress.value = 0;
  statusText.textContent = "正在连接…";
  const xhr = new XMLHttpRequest();
  active = xhr;
  xhr.upload.onprogress = event => {
    if (!event.lengthComputable || !event.total) return;
    progress.value = Math.floor(event.loaded * 100 / event.total);
    statusText.textContent = progress.value === 100 ? "正在确认接收…" : "已上传 " + progress.value + "%";
  };
  xhr.onloadend = () => {
    active = null;
    busy(false);
    if (xhr.status !== 429) code.value = "";
    if (xhr.status !== 200) {
      error.textContent = notices[xhr.status] || uncertain;
      return;
    }
    selected = null;
    form.reset();
    document.getElementById("name").textContent = "";
    form.hidden = true;
    success.hidden = false;
    success.focus();
  };
  xhr.open("POST", "/attach");
  xhr.timeout = 300000;
  xhr.setRequestHeader("Content-Type", "application/octet-stream");
  xhr.setRequestHeader("X-MagpieX-Code", digits);
  xhr.setRequestHeader("X-MagpieX-Format", selected.format);
  xhr.send(selected.file);
});

window.addEventListener("pagehide", () => {
  code.value = "";
});
busy(false);
