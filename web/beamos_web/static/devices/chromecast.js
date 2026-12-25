"use strict";

// Chromecast or Google TV: added by its address in one step, with no PIN. Registered before settings.js runs.
(function () {
  var BW = window.BW;

  BW.registerDevice({
    kind: "chromecast",
    label: "Chromecast",
    icon: "chromecast",
    playing: "Opened in the built-in cast player.",
    setup: function (ui) {
      var els = {
        ccSubmit: ui.$("cc-submit"),
        ccCancel: ui.$("cc-cancel"),
        ccHost: ui.$("cc-host"),
        ccName: ui.$("cc-name"),
        ccProgress: ui.$("cc-progress"),
        ccPanel: ui.$("cc-panel"),
        ccHostError: ui.$("cc-host-error"),
        ccNameError: ui.$("cc-name-error"),
        ccError: ui.$("cc-error"),
        ccStart: ui.$("cc-start"),
        ccForm: ui.$("cc-form")
      };
      var form = { host: els.ccHost, hostError: els.ccHostError, error: els.ccError, submit: els.ccSubmit };
      var ccBusy = false; // true while an add is in flight: Cancel and Add are held

      // Chromecast panel: one step, the server connects to the address (up to 10 s) and saves it.

      function setCcBusy(on) {
        ui.setAdding(on);
        ui.setBusy(els.ccSubmit, on);
        els.ccCancel.disabled = on;
        els.ccHost.readOnly = on;
        els.ccName.readOnly = on;
        els.ccProgress.textContent = on
          ? "Connecting to " + (ui.found ? els.ccName.value.trim() || ui.found.name || "the Chromecast" : els.ccHost.value.trim()) + "\u2026 This can take up to 20 seconds."
          : "";
      }

      // Focus goes back to the list only when no other panel is open.
      function closeCcPanel() {
        els.ccPanel.hidden = true;
        if (!ui.panelOpen()) {
          ui.addStart.hidden = false;
          ui.addTv.focus();
        }
      }

      function openCc(found) {
        ui.fillFields(found, els.ccName, els.ccHost);
        BW.setError(els.ccHostError, els.ccHost, "");
        BW.setError(els.ccNameError, els.ccName, "");
        BW.setError(els.ccError, null, "");
        ui.kindPanel.hidden = true;
        els.ccPanel.hidden = false;
        if (found) els.ccSubmit.focus();
        else els.ccHost.focus();
      }

      els.ccStart.addEventListener("click", function () { openCc(); });

      els.ccCancel.addEventListener("click", function () {
        if (!ccBusy) closeCcPanel();
      });

      els.ccPanel.addEventListener("keydown", function (e) {
        if (e.key !== "Escape") return;
        e.preventDefault();
        els.ccCancel.click();
      });

      els.ccForm.addEventListener("submit", function (e) {
        e.preventDefault();
        if (ccBusy) return;
        var host = els.ccHost.value.trim();
        var name = els.ccName.value.trim();
        var hostOk = ui.IPV4.test(host);
        var nameOk = name.length <= 40;
        BW.setError(els.ccHostError, els.ccHost, hostOk ? "" : "Enter an IPv4 address like 192.168.1.30.");
        BW.setError(els.ccNameError, els.ccName, nameOk ? "" : "Use 40 characters or fewer.");
        BW.setError(els.ccError, null, "");
        if (!hostOk) {
          ui.hostError(form, els.ccHostError.textContent, ui.FOUND_BAD);
          return;
        }
        if (!nameOk) {
          els.ccName.focus();
          return;
        }
        var body = { kind: "chromecast", host: host };
        if (name) body.name = name;
        var my = ui.seq;
        ccBusy = true;
        setCcBusy(true);
        ui.send("POST", "/api/tvs", body).then(function (res) {
          if (!res || my !== ui.seq) return;
          ccBusy = false;
          setCcBusy(false);
          if (res.status === 201 && res.data && Array.isArray(res.data.tvs)) {
            ui.tvs = res.data.tvs;
            ui.publishTvs();
            var added = null;
            ui.tvs.forEach(function (t) {
              if (t.kind === "chromecast" && t.host === host) added = t;
            });
            els.ccHost.value = "";
            els.ccName.value = "";
            closeCcPanel();
            ui.highlight(added ? added.id : null);
            ui.setResult("Added " + (added ? added.name : "the Chromecast") + ".");
            return;
          }
          var code = BW.errorCode(res);
          var msg = BW.errorMessage(res, "Couldn't add the Chromecast. Try again.");
          if (code === "tv_unreachable") {
            ui.hostError(form, "Nothing answered as a Chromecast at " + host +
              ". Check the address, and that the TV is on and on the same network.", ui.FOUND_SILENT);
          } else if (code === "invalid_tv") {
            var why = ui.explainInvalidTv(host, name, msg);
            if (why.field === "name") {
              BW.setError(els.ccNameError, els.ccName, why.text);
              els.ccName.focus();
            } else {
              ui.hostError(form, why.text, why.found);
            }
          } else {
            BW.setError(els.ccError, null, msg);
            els.ccSubmit.focus();
          }
        }).catch(function () {
          if (my !== ui.seq) return;
          ccBusy = false;
          setCcBusy(false);
          BW.setError(els.ccError, null, ui.NETWORK);
          els.ccSubmit.focus();
        });
      });

      return {
        el: els.ccPanel,
        open: openCc,
        clear: function () {
          els.ccHost.value = "";
          els.ccName.value = "";
        },
        reset: function () {
          ccBusy = false;
          setCcBusy(false);
          els.ccPanel.hidden = true;
          els.ccHost.value = "";
          els.ccName.value = "";
          [els.ccHostError, els.ccNameError, els.ccError].forEach(function (node) {
            BW.setError(node, null, "");
          });
        }
      };
    }
  });
})();
