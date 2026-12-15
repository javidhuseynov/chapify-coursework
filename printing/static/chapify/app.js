/* Chapify: small progressive enhancements. The app works fully without JavaScript;
   the server always checks the file, counts the pages and calculates the
   authoritative price. */
(function () {
  "use strict";

  var MAX_BYTES = 5 * 1024 * 1024;

  function formatSize(bytes) {
    return bytes >= 1048576
      ? (bytes / 1048576).toFixed(1) + " MB"
      : Math.max(1, Math.round(bytes / 1024)) + " KB";
  }

  // 1. Upload: show the chosen file, check it, and preview it before uploading.
  //    The preview is the browser's own PDF viewer showing a local copy of the
  //    file (a blob: URL); nothing is sent to the server until the form is submitted.
  document.querySelectorAll("[data-dropzone]").forEach(function (zone) {
    var input = zone.querySelector('input[type="file"]');
    var output = zone.querySelector("[data-file-name]");
    var form = zone.closest("form");
    var problem = form && form.querySelector("[data-file-problem]");
    var preview = form && form.querySelector("[data-upload-preview]");
    var frame = preview && preview.querySelector("[data-preview-frame]");
    var clear = preview && preview.querySelector("[data-clear-file]");
    var currentUrl = null;
    if (!input || !output) return;

    function hidePreview() {
      if (currentUrl) { URL.revokeObjectURL(currentUrl); currentUrl = null; }
      if (frame) frame.removeAttribute("src");
      if (preview) preview.hidden = true;
      zone.classList.remove("has-file");
    }

    function showProblem(message) {
      hidePreview();
      if (problem) { problem.textContent = message; problem.hidden = !message; }
    }

    function looksLikePdf(file, callback) {
      // Same rule as the server: the "%PDF-" signature within the first 1 KB.
      if (!window.FileReader || !file.slice) { callback(true); return; }
      var reader = new FileReader();
      reader.onload = function () { callback(String(reader.result).indexOf("%PDF-") !== -1); };
      reader.onerror = function () { callback(true); };
      reader.readAsBinaryString(file.slice(0, 1024));
    }

    input.addEventListener("change", function () {
      var file = input.files && input.files[0];
      showProblem("");
      if (!file) { output.textContent = ""; return; }
      output.textContent = file.name + " (" + formatSize(file.size) + ")";

      if (!/\.pdf$/i.test(file.name)) { showProblem("Only PDF files can be printed. Choose a file that ends in .pdf."); return; }
      if (file.size > MAX_BYTES) { showProblem("This file is " + formatSize(file.size) + ". The maximum is 5 MB."); return; }

      looksLikePdf(file, function (ok) {
        if (!ok) { showProblem("This file is not a real PDF, even though its name ends in .pdf."); return; }
        if (!preview || !frame || !window.URL || !URL.createObjectURL) return;
        if (currentUrl) URL.revokeObjectURL(currentUrl);
        // Always shown as a PDF, whatever type the file claims to be.
        currentUrl = URL.createObjectURL(new Blob([file], { type: "application/pdf" }));
        frame.src = currentUrl;
        frame.title = "Preview of " + file.name;
        preview.hidden = false;
        zone.classList.add("has-file");
      });
    });

    if (clear) {
      clear.addEventListener("click", function () {
        input.value = "";
        output.textContent = "";
        showProblem("");
        input.focus();
      });
    }

    ["dragenter", "dragover"].forEach(function (name) {
      zone.addEventListener(name, function () { zone.classList.add("is-dragging"); });
    });
    ["dragleave", "drop"].forEach(function (name) {
      zone.addEventListener(name, function () { zone.classList.remove("is-dragging"); });
    });
  });

  // Admin choices that apply as soon as they are made (e.g. who can use a printer).
  // Without JavaScript the form shows an Apply button instead.
  document.querySelectorAll("form[data-autosubmit]").forEach(function (autoForm) {
    autoForm.addEventListener("change", function () {
      autoForm.querySelectorAll("select").forEach(function (select) { select.setAttribute("aria-busy", "true"); });
      autoForm.submit();
    });
  });

  // 2. Print settings: page selection, output choice and live price estimate.
  var dataNode = document.getElementById("pricing-data");
  var form = document.querySelector("[data-price-form]");
  var output = document.querySelector("[data-price-estimate]");
  if (!dataNode || !form || !output) return;

  var pricing = JSON.parse(dataNode.textContent);
  var rangeBox = form.querySelector("[data-page-range]");
  var rangeInput = rangeBox && rangeBox.querySelector("input");
  var rangeInfo = form.querySelector("[data-page-range-info]");
  var printOptions = form.querySelector("[data-print-options]");
  var estimateLabel = form.querySelector("[data-estimate-label]");
  var rangeHelp = rangeInfo ? rangeInfo.textContent : "";

  function selected(name) {
    var checked = form.querySelector('input[name="' + name + '"]:checked');
    if (checked) return checked.value;
    var field = form.querySelector('[name="' + name + '"]');
    return field ? field.value : null;
  }

  // Mirrors printing/page_ranges.py: returns the number of selected pages or an error text.
  function countPages(text, total) {
    text = (text || "").trim();
    if (!text) return { error: "Type the pages you want, for example 1-3, 5." };
    var pages = {};
    var parts = text.split(",");
    for (var i = 0; i < parts.length; i++) {
      var part = parts[i].trim();
      if (!part) continue;
      var match = /^(\d+)(?:\s*-\s*(\d+))?$/.exec(part);
      if (!match) return { error: '"' + part.slice(0, 20) + '" is not a page or a range.' };
      var first = parseInt(match[1], 10);
      var last = match[2] ? parseInt(match[2], 10) : first;
      if (first < 1) return { error: "Page numbers start at 1." };
      if (first > last) return { error: "The range " + first + "-" + last + " is backwards." };
      if (last > total) return { error: "The document has " + total + " page" + (total === 1 ? "" : "s") + ", so page " + last + " does not exist." };
      for (var page = first; page <= last; page++) pages[page] = true;
    }
    var count = Object.keys(pages).length;
    return count ? { count: count } : { error: "Choose at least one page." };
  }

  function selectedPages() {
    if (selected("page_choice") !== "CUSTOM") return { count: pricing.pages };
    return countPages(rangeInput ? rangeInput.value : "", pricing.pages);
  }

  function update() {
    var custom = selected("page_choice") === "CUSTOM";
    var digitalOnly = selected("output") === "DIGITAL";
    if (rangeBox) rangeBox.hidden = !custom;
    if (printOptions) printOptions.hidden = digitalOnly;

    var pages = selectedPages();
    if (rangeInfo) {
      if (!custom) { rangeInfo.textContent = rangeHelp; rangeInfo.classList.remove("is-error"); }
      else if (pages.error) {
        rangeInfo.textContent = (rangeInput && rangeInput.value.trim()) ? pages.error : rangeHelp;
        rangeInfo.classList.toggle("is-error", !!(rangeInput && rangeInput.value.trim()));
      } else {
        rangeInfo.textContent = pages.count + " of " + pricing.pages + " page" + (pricing.pages === 1 ? "" : "s") + " selected.";
        rangeInfo.classList.remove("is-error");
      }
    }

    var scanFee = Math.round(pricing.scan_pages * pricing.scan_price * 100 + 1e-9) / 100;
    var printFee = 0;
    if (!digitalOnly) {
      var copies = parseInt(selected("copies"), 10);
      var color = pricing.color[selected("color_mode")];
      var paper = pricing.paper[selected("paper_format")];
      var duplex = pricing.duplex[selected("duplex_mode")];
      if (pages.error || !copies || copies < 1 || !color || !paper || !duplex) { output.textContent = "-"; return; }
      printFee = Math.round(pages.count * copies * pricing.base * color * paper * duplex * 100 + 1e-9) / 100;
    }
    if (estimateLabel) {
      estimateLabel.textContent = digitalOnly
        ? "Estimated price for the digital copy"
        : "Estimated price for " + pages.count + " page" + (pages.count === 1 ? "" : "s") + " per copy";
    }
    output.textContent = (scanFee + printFee).toFixed(2);
  }

  if (rangeInput) {
    // Typing a selection means "only these pages".
    rangeInput.addEventListener("focus", function () {
      var custom = form.querySelector('input[name="page_choice"][value="CUSTOM"]');
      if (custom && !custom.checked) { custom.checked = true; update(); }
    });
  }

  form.addEventListener("input", update);
  form.addEventListener("change", function (event) {
    update();
    if (rangeInput && event.target.name === "page_choice" && event.target.value === "CUSTOM") rangeInput.focus();
  });
  update();
})();
