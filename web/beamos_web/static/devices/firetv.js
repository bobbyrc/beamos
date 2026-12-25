"use strict";

// Fire TV: added by its address, then approved on the TV (ADB Debugging). Registered before settings.js runs.
(function () {
  var BW = window.BW;

  BW.registerDevice({
    kind: "firetv",
    label: "Fire TV",
    icon: "firetv",
    playing: "Playing in the TV's Silk browser.",
    setup: function (ui) {
      var els = {
        fireConnect: ui.$("fire-connect"),
        fireName: ui.$("fire-name"),
        fireHost: ui.$("fire-host"),
        firePanel: ui.$("fire-panel"),
        fireStep2: ui.$("fire-step2"),
        fireStep1: ui.$("fire-step1"),
        fireError1: ui.$("fire-error1"),
        fireStep2Count: ui.$("fire-step2-count"),
        fireAsk: ui.$("fire-ask"),
        fireStep2Title: ui.$("fire-step2-title"),
        fireExpiry: ui.$("fire-expiry"),
        fireBar: ui.$("fire-expiry-bar"),
        fireNameError: ui.$("fire-name-error"),
        fireHostError: ui.$("fire-host-error"),
        fireSetup: ui.$("fire-setup"),
        fireStart: ui.$("fire-start"),
        fireCancel1: ui.$("fire-cancel1"),
        fireCancel2: ui.$("fire-cancel2")
      };
      var form = { host: els.fireHost, hostError: els.fireHostError, error: els.fireError1, submit: els.fireConnect };
      // Fire TV panel: step 1 takes the name and address; step 2 waits while the viewer allows the
      // computer on the TV. The pairing lives in `pairing` (protocol "adb"), so the list shows it as in progress.

      var fireAttempt = 0; // one per Connect and per close; an answer for an older number is stale

      function setFireBusy(on) {
        ui.setBusy(els.fireConnect, on);
        els.fireName.readOnly = on;
        els.fireHost.readOnly = on;
      }

      function closeFirePanel() {
        fireAttempt++; // an answer still on its way is for a connect the viewer left
        setFireBusy(false);
        ui.stopTimer();
        ui.pairing = null;
        ui.renderList();
        els.firePanel.hidden = true;
        ui.addStart.hidden = false;
        ui.addTv.focus();
      }

      function backToFireStep1(message) {
        ui.stopTimer();
        ui.pairing = null;
        ui.renderList();
        els.fireStep2.hidden = true;
        els.fireStep1.hidden = false;
        BW.setError(els.fireError1, null, message);
        els.fireConnect.focus();
      }

      // A pairing that started from a row answers in that row, as Apple TV's refused PIN does.
      function failFire(p, message) {
        if (p.repair) {
          ui.rowError(p.tvId, message);
          closeFirePanel();
          var again = ui.rowControl(p.tvId, "again");
          if (again) again.focus();
          return;
        }
        backToFireStep1(message);
      }

      function onFirePaired(p, list) {
        ui.stopTimer();
        ui.pairing = null;
        ui.tvs = list;
        ui.publishTvs();
        var fresh = p.tvId;
        if (!p.repair) {
          ui.tvs.forEach(function (t) {
            if (t.host === p.host) fresh = t.id;
          });
        }
        if (p.tvId) ui.rowError(p.tvId, "");
        els.fireName.value = "";
        els.fireHost.value = "";
        els.firePanel.hidden = true;
        els.fireStep2.hidden = true;
        els.fireStep1.hidden = false;
        ui.addStart.hidden = false;
        ui.highlight(fresh);
        ui.setResult("Paired " + p.tvName + ".");
        ui.addTv.focus();
      }

      function goFireStep2() {
        ui.showOnly(els.firePanel);
        els.fireStep1.hidden = true;
        els.fireStep2.hidden = false;
        els.fireStep2Count.hidden = ui.pairing.repair;
        els.fireAsk.textContent = ui.pairing.tvName + " should now ask \u201cAllow USB debugging?\u201d.";
        BW.setError(els.fireError1, null, "");
        els.fireStep2Title.focus();
        ui.startCountdown(els.fireExpiry, els.fireBar, true);
        var p = ui.pairing;
        setTimeout(function () { pollApproval(p); }, 1500);
      }

      // One request at a time: the next poll is scheduled only after this answer.
      function pollApproval(p) {
        if (ui.pairing !== p) return;
        var my = ui.seq;
        ui.send("POST", "/api/pairing/" + encodeURIComponent(p.id) + "/approval", {}).then(function (res) {
          if (!res || my !== ui.seq || ui.pairing !== p) return;
          if (res.status === 202) {
            setTimeout(function () { pollApproval(p); }, 1500);
            return;
          }
          if (res.status === 200 && res.data && Array.isArray(res.data.tvs)) {
            onFirePaired(p, res.data.tvs);
            return;
          }
          failFire(p, BW.errorMessage(res, "Couldn't finish pairing with " + p.tvName + ". Start again."));
        }).catch(function () {
          if (my !== ui.seq || ui.pairing !== p) return;
          if (Date.now() > p.deadline + 20000) {
            failFire(p, ui.NETWORK);
            return;
          }
          setTimeout(function () { pollApproval(p); }, 1500);
        });
      }

      function openFire(found) {
        ui.fillFields(found, els.fireName, els.fireHost);
        BW.setError(els.fireNameError, els.fireName, "");
        BW.setError(els.fireHostError, els.fireHost, "");
        BW.setError(els.fireError1, null, "");
        ui.kindPanel.hidden = true;
        els.firePanel.hidden = false;
        els.fireStep1.hidden = false;
        els.fireStep2.hidden = true;
        els.fireSetup.hidden = !!found;
        if (found) els.fireConnect.focus();
        else els.fireName.focus();
      }

      els.fireStart.addEventListener("click", function () { openFire(); });

      els.fireCancel1.addEventListener("click", closeFirePanel);

      els.fireCancel2.addEventListener("click", function () {
        var p = ui.pairing;
        if (!p) return;
        ui.send("DELETE", "/api/pairing/" + encodeURIComponent(p.id)).then(null, function () {});
        closeFirePanel();
      });

      els.firePanel.addEventListener("keydown", function (e) {
        if (e.key !== "Escape") return;
        e.preventDefault();
        (els.fireStep1.hidden ? els.fireCancel2 : els.fireCancel1).click();
      });

      els.fireStep1.addEventListener("submit", function (e) {
        e.preventDefault();
        var name = els.fireName.value.trim();
        var host = els.fireHost.value.trim();
        var nameOk = name.length >= 1 && name.length <= 40;
        var hostOk = ui.IPV4.test(host);
        BW.setError(els.fireNameError, els.fireName, nameOk ? "" : "Enter a name of 1 to 40 characters.");
        BW.setError(els.fireHostError, els.fireHost, hostOk ? "" : "Enter an IPv4 address like 192.168.1.40.");
        BW.setError(els.fireError1, null, "");
        if (!nameOk) {
          els.fireName.focus();
          return;
        }
        if (!hostOk) {
          ui.hostError(form, els.fireHostError.textContent, ui.FOUND_BAD);
          return;
        }
        var my = ui.seq;
        var attempt = ++fireAttempt;
        setFireBusy(true);
        ui.send("POST", "/api/pairing", { kind: "firetv", name: name, host: host }).then(function (res) {
          if (!res || my !== ui.seq) return;
          if (attempt !== fireAttempt) {
            // Cancelled or replaced while connecting: undo a pairing it started, and show nothing.
            if (res.status === 201 && res.data && res.data.pairing) {
              ui.send("DELETE", "/api/pairing/" + encodeURIComponent(res.data.pairing.id)).then(null, function () {});
            }
            return;
          }
          setFireBusy(false);
          if (res.status === 201 && res.data && res.data.pairing) {
            var pr = res.data.pairing;
            ui.pairing = {
              id: pr.id,
              tvName: name,
              tvId: null,
              host: host,
              deadline: Date.now() + pr.expiresIn * 1000,
              repair: false,
              expired: false,
              protocol: "adb"
            };
            goFireStep2();
            return;
          }
          var code = BW.errorCode(res);
          var msg = BW.errorMessage(res, "Couldn't start pairing. Try again.");
          if (code === "tv_unreachable") {
            ui.hostError(form, "No Fire TV answered at " + host +
              ". Check the address, that the TV is on, and that ADB Debugging is turned on.",
              "The TV didn't answer. Check that it is on and that ADB Debugging is turned on, then search again.");
          } else if (code === "invalid_tv") {
            var why = ui.explainInvalidTv(host, name, msg);
            if (why.field === "name") {
              BW.setError(els.fireNameError, els.fireName, why.text);
              els.fireName.focus();
            } else {
              ui.hostError(form, why.text, why.found);
            }
          } else {
            BW.setError(els.fireError1, null, msg);
          }
        }).catch(function () {
          if (my !== ui.seq || attempt !== fireAttempt) return;
          setFireBusy(false);
          BW.setError(els.fireError1, null, ui.NETWORK);
        });
      });

      ui.$("find-fire").addEventListener("click", function () {
        ui.stopFind();
        openFire();
      });

      return {
        el: els.firePanel,
        open: openFire,
        resume: goFireStep2,
        clear: function () {
          els.fireName.value = "";
          els.fireHost.value = "";
        },
        reset: function () {
          setFireBusy(false);
          els.firePanel.hidden = true;
          els.fireStep1.hidden = false;
          els.fireStep2.hidden = true;
          els.fireName.value = "";
          els.fireHost.value = "";
          [els.fireNameError, els.fireHostError, els.fireError1].forEach(function (node) {
            BW.setError(node, null, "");
          });
        }
      };
    }
  });
})();
