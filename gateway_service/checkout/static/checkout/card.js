// Card form helpers: the expiry date is typed as digits and shown as MM/YY.
(function () {
  "use strict";

  var expiry = document.querySelector("input[name=expiry]");
  if (!expiry) return;

  function format(digits, deleting) {
    // "4" -> "04": a month cannot start with 2-9, so the 0 is added for the user.
    if (digits.length === 1 && digits > "1") digits = "0" + digits;
    if (digits.length > 2) return digits.slice(0, 2) + "/" + digits.slice(2, 4);
    // After two digits the slash appears by itself, unless the user is deleting.
    if (digits.length === 2 && !deleting) return digits + "/";
    return digits;
  }

  expiry.addEventListener("input", function (event) {
    var deleting = (event.inputType || "").indexOf("delete") === 0;
    var digits = expiry.value.replace(/\D/g, "").slice(0, 4);
    expiry.value = format(digits, deleting);
  });
})();
