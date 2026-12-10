for (const input of document.querySelectorAll('input[type="file"][name="files"]')) {
  const status = document.createElement("span");
  status.setAttribute("role", "status");
  input.after(status);
  input.addEventListener("change", () => {
    const files = Array.from(input.files);
    let message = "";
    if (input.multiple && (files.length < 2 || files.length > 4)) {
      message = "请选择 2–4 份报价。";
    } else if (files.some(file => file.size > 4 * 1024 * 1024 || file.size === 0)) {
      message = "每份报价应有内容且不超过 4 MB。";
    }
    input.setCustomValidity(message);
    status.textContent = message;
  });
}
