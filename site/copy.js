for (const block of document.querySelectorAll(".cmd")) {
  const code = block.querySelector("code");
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Copy";
  button.setAttribute("aria-live", "polite");
  let reset;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(code.textContent);
      button.textContent = "Copied";
    } catch {
      getSelection().selectAllChildren(code);
      button.textContent = "Selected";
    }
    clearTimeout(reset);
    reset = setTimeout(() => (button.textContent = "Copy"), 2000);
  });
  block.append(button);
}
