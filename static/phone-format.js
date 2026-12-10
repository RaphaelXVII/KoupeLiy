// Live US phone-number formatting for the join form.
// As the user types, digits are grouped as XXX-XXX-XXXX with dashes inserted
// automatically. Non-digits are ignored and input is capped at 10 digits.
// This is purely a convenience layer: the server still validates the number,
// so the form works even if this script doesn't run.
(function () {
  "use strict";

  // Turn a raw string into a dash-formatted US phone number.
  // "5551234567" -> "555-123-4567", "555123" -> "555-123".
  function formatUsPhone(raw) {
    var digits = (raw || "").replace(/\D/g, "").slice(0, 10);
    var len = digits.length;
    if (len < 4) {
      return digits;
    }
    if (len < 7) {
      return digits.slice(0, 3) + "-" + digits.slice(3);
    }
    return digits.slice(0, 3) + "-" + digits.slice(3, 6) + "-" + digits.slice(6);
  }

  // Format the existing field value and handle later edits as the customer types.
  function attach(input) {
    if (!input) {
      return;
    }

    // Format whatever is already there (e.g. a value kept after a form error).
    input.value = formatUsPhone(input.value);

    input.addEventListener("input", function () {
      var selectionAtEnd = input.selectionStart === input.value.length;
      var formatted = formatUsPhone(input.value);
      input.value = formatted;

      // When typing at the end (the common case), keep the caret at the end so
      // the auto-inserted dash doesn't strand the cursor behind it.
      if (selectionAtEnd) {
        input.setSelectionRange(formatted.length, formatted.length);
      }
    });
  }

  // Wait until the join form exists before looking up its phone field.
  document.addEventListener("DOMContentLoaded", function () {
    attach(document.getElementById("phone"));
  });
})();
