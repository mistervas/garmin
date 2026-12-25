import Toybox.Application;
import Toybox.Application.Properties;
import Toybox.Application.Storage;
import Toybox.Communications;
import Toybox.Lang;
import Toybox.System;

class ApiService {
    private const KEY_TOKEN = "device_token";
    private const KEY_UID = "device_uid";
    private const KEY_PAIR_QR_SIZE = "pair_qr_size";
    private const KEY_PAIR_QR_BITS = "pair_qr_bits";
    private const KEY_HOST = "host_display";
    private const KEY_CARDS = "cards_cache";
    private const KEY_PENDING_ACTIONS = "pending_actions_cache";
    private const KEY_PAIRED = "is_paired";
    private const KEY_IS_PRO = "is_pro";
    private const KEY_SYNC_VER = "sync_version";
    private const KEY_SORT_MODE = "sort_mode";
    private const KEY_USAGE_QUEUE = "usage_queue";

    private var _pairCallback as Method(ok as Boolean, message as String) as Void or Null = null;
    private var _syncCallback as Method(ok as Boolean, message as String) as Void or Null = null;
    private var _actionCallback as Method(ok as Boolean, message as String) as Void or Null = null;
    private var _usageSyncInFlight as Boolean = false;

    function getServerUrl() as String {
        try {
            var val = Properties.getValue("serverUrl");
            if (val instanceof String && val.length() > 8) {
                var url = val as String;
                var tail = url.substring(url.length() - 1, url.length());
                if (tail != null && tail.equals("/")) {
                    var trimmed = url.substring(0, url.length() - 1);
                    if (trimmed != null) {
                        return trimmed;
                    }
                }
                return url;
            }
        } catch (ex) {
        }
        return "https://watchcards-production.up.railway.app";
    }

    function getDeviceToken() as String or Null {
        var tok = Storage.getValue(KEY_TOKEN);
        return (tok instanceof String) ? tok : null;
    }

    function getUid() as String or Null {
        var uid = Storage.getValue(KEY_UID);
        return (uid instanceof String) ? uid : null;
    }

    function getPairQrSize() as Number {
        var sz = Storage.getValue(KEY_PAIR_QR_SIZE);
        return (sz instanceof Number) ? (sz as Number) : 0;
    }

    function getPairQrBits() as String or Null {
        var bits = Storage.getValue(KEY_PAIR_QR_BITS);
        return (bits instanceof String) ? (bits as String) : null;
    }

    function getHostDisplay() as String {
        var host = Storage.getValue(KEY_HOST);
        return (host instanceof String) ? host : "watchcards.up.railway.app";
    }

    function isPaired() as Boolean {
        var paired = Storage.getValue(KEY_PAIRED);
        return (paired instanceof Boolean) ? (paired as Boolean) : false;
    }

    function isPro() as Boolean {
        var pro = Storage.getValue(KEY_IS_PRO);
        return (pro instanceof Boolean) ? (pro as Boolean) : false;
    }

    function getSyncVersion() as Number {
        var ver = Storage.getValue(KEY_SYNC_VER);
        return (ver instanceof Number) ? (ver as Number) : 0;
    }

    function getSortMode() as String {
        var mode = Storage.getValue(KEY_SORT_MODE);
        return (mode instanceof String) ? (mode as String) : "auto";
    }

    function getUsageQueue() as Dictionary {
        var q = Storage.getValue(KEY_USAGE_QUEUE);
        if (q instanceof Dictionary) {
            return q as Dictionary;
        }
        return {};
    }

    function getCachedCards() as Array<Dictionary> {
        var cards = Storage.getValue(KEY_CARDS);
        if (cards instanceof Array) {
            return cards as Array<Dictionary>;
        }
        return [] as Array<Dictionary>;
    }

    function getPendingActions() as Array<Dictionary> {
        var actions = Storage.getValue(KEY_PENDING_ACTIONS);
        if (actions instanceof Array) {
            return actions as Array<Dictionary>;
        }
        return [] as Array<Dictionary>;
    }

    function resetPairing() as Void {
        Storage.deleteValue(KEY_TOKEN);
        Storage.deleteValue(KEY_UID);
        Storage.deleteValue(KEY_PAIR_QR_SIZE);
        Storage.deleteValue(KEY_PAIR_QR_BITS);
        Storage.deleteValue(KEY_PAIRED);
        Storage.deleteValue(KEY_CARDS);
        Storage.deleteValue(KEY_PENDING_ACTIONS);
        Storage.deleteValue(KEY_IS_PRO);
        Storage.deleteValue(KEY_SYNC_VER);
        Storage.deleteValue(KEY_SORT_MODE);
        Storage.deleteValue(KEY_USAGE_QUEUE);
    }

    function recordCardOpen(cardUid as String) as Void {
        // 1. Queue delta for backend sync (survives offline use with no phone)
        var queue = getUsageQueue();
        var curDelta = queue[cardUid];
        var nextDelta = (curDelta instanceof Number) ? ((curDelta as Number) + 1) : 1;
        queue[cardUid] = nextDelta;
        Storage.setValue(KEY_USAGE_QUEUE, queue);

        // 2. Increment local cache use_count and re-sort offline using unified rule
        // (manual_rank always has priority over auto-favorites)
        var cards = getCachedCards();
        var updated = [] as Array<Dictionary>;
        for (var i = 0; i < cards.size(); i++) {
            var card = cards[i];
            var uid = card["card_uid"];
            if (uid instanceof String && (uid as String).equals(cardUid)) {
                var cnt = card["use_count"];
                var nextCnt = (cnt instanceof Number) ? ((cnt as Number) + 1) : 1;
                card["use_count"] = nextCnt;
            }
            updated.add(card);
        }
        updated = sortCardsByUsage(updated);
        Storage.setValue(KEY_CARDS, updated);

        // 3. Best-effort background upload if watch is connected
        flushUsageQueue();
    }

    private function sortCardsByUsage(cards as Array<Dictionary>) as Array<Dictionary> {
        var pinned = [] as Array<Dictionary>;
        var unpinned = [] as Array<Dictionary>;
        for (var i = 0; i < cards.size(); i++) {
            var c = cards[i];
            if (c["manual_rank"] instanceof Number) {
                pinned.add(c);
            } else {
                unpinned.add(c);
            }
        }
        // Keep manually ordered cards sorted by manual_rank ASC
        for (var p = 1; p < pinned.size(); p++) {
            var pKey = pinned[p];
            var pRank = pKey["manual_rank"] as Number;
            var pj = p - 1;
            while (pj >= 0) {
                var pCur = pinned[pj];
                if ((pCur["manual_rank"] as Number) > pRank) {
                    pinned[pj + 1] = pCur;
                    pj -= 1;
                } else {
                    break;
                }
            }
            pinned[pj + 1] = pKey;
        }
        // Sort unpinned cards by auto-favorites (use_count DESC)
        for (var u = 1; u < unpinned.size(); u++) {
            var uKey = unpinned[u];
            var uCount = (uKey["use_count"] instanceof Number) ? (uKey["use_count"] as Number) : 0;
            var uj = u - 1;
            while (uj >= 0) {
                var uCur = unpinned[uj];
                var curCount = (uCur["use_count"] instanceof Number) ? (uCur["use_count"] as Number) : 0;
                if (curCount < uCount) {
                    unpinned[uj + 1] = uCur;
                    uj -= 1;
                } else {
                    break;
                }
            }
            unpinned[uj + 1] = uKey;
        }
        var result = [] as Array<Dictionary>;
        for (var a = 0; a < pinned.size(); a++) { result.add(pinned[a]); }
        for (var b = 0; b < unpinned.size(); b++) { result.add(unpinned[b]); }
        return result;
    }

    function flushUsageQueue() as Void {
        if (_usageSyncInFlight) {
            return;
        }
        var token = getDeviceToken();
        if (token == null) {
            return;
        }
        var queue = getUsageQueue();
        var keys = queue.keys();
        if (keys.size() == 0) {
            return;
        }
        var events = [] as Array<Dictionary>;
        for (var i = 0; i < keys.size(); i++) {
            var k = keys[i];
            var v = queue[k];
            if (k instanceof String && v instanceof Number && (v as Number) > 0) {
                events.add({
                    "card_uid" => k,
                    "delta" => v
                });
            }
        }
        if (events.size() == 0) {
            return;
        }
        _usageSyncInFlight = true;
        var url = getServerUrl() + "/api/watch/cards/usage?token=" + token;
        var params = {
            "events" => events
        };
        var options = {
            :method => Communications.HTTP_REQUEST_METHOD_POST,
            :headers => {
                "Content-Type" => Communications.REQUEST_CONTENT_TYPE_JSON
            },
            :responseType => Communications.HTTP_RESPONSE_CONTENT_TYPE_JSON
        };
        Communications.makeWebRequest(url, params, options, method(:onUsageFlushResponse));
    }

    function onUsageFlushResponse(responseCode as Number, data as Dictionary or String or Null) as Void {
        _usageSyncInFlight = false;
        if (responseCode == 200) {
            Storage.deleteValue(KEY_USAGE_QUEUE);
        }
    }

    function setSortMode(mode as String, callback as Method(ok as Boolean, message as String) as Void) as Void {
        Storage.setValue(KEY_SORT_MODE, mode);
        if (mode.equals("auto")) {
            Storage.setValue(KEY_CARDS, sortCardsByUsage(getCachedCards()));
        }
        _actionCallback = callback;
        var token = getDeviceToken();
        if (token == null) {
            if (_actionCallback != null) {
                _actionCallback.invoke(true, mode);
            }
            return;
        }
        var url = getServerUrl() + "/api/watch/sort-mode?token=" + token;
        var params = {
            "sort_mode" => mode
        };
        var options = {
            :method => Communications.HTTP_REQUEST_METHOD_PATCH,
            :headers => {
                "Content-Type" => Communications.REQUEST_CONTENT_TYPE_JSON
            },
            :responseType => Communications.HTTP_RESPONSE_CONTENT_TYPE_JSON
        };
        Communications.makeWebRequest(url, params, options, method(:onSortModeResponse));
    }

    function onSortModeResponse(responseCode as Number, data as Dictionary or String or Null) as Void {
        if (_actionCallback != null) {
            _actionCallback.invoke(responseCode == 200, "Mode updated");
        }
    }

    function startChooseLoyalty(callback as Method(ok as Boolean, message as String) as Void) as Void {
        _pairCallback = callback;
        var existingToken = getDeviceToken();
        var settings = System.getDeviceSettings();
        var devName = (settings.partNumber != null) ? settings.partNumber : "Garmin Venu 2";

        if (existingToken == null) {
            var url = getServerUrl() + "/api/pair/start";
            var params = {
                "device_name" => devName
            };
            var options = {
                :method => Communications.HTTP_REQUEST_METHOD_POST,
                :headers => {
                    "Content-Type" => Communications.REQUEST_CONTENT_TYPE_JSON
                },
                :responseType => Communications.HTTP_RESPONSE_CONTENT_TYPE_JSON
            };
            Communications.makeWebRequest(url, params, options, method(:onPairResponse));
        } else {
            var relinkUrl = getServerUrl() + "/api/pair/relink?token=" + existingToken;
            var relinkOptions = {
                :method => Communications.HTTP_REQUEST_METHOD_POST,
                :headers => {
                    "Content-Type" => Communications.REQUEST_CONTENT_TYPE_JSON
                },
                :responseType => Communications.HTTP_RESPONSE_CONTENT_TYPE_JSON
            };
            Communications.makeWebRequest(relinkUrl, {}, relinkOptions, method(:onPairResponse));
        }
    }

    function onPairResponse(responseCode as Number, data as Dictionary or String or Null) as Void {
        if (responseCode == 200 && data instanceof Dictionary) {
            var dict = data as Dictionary;
            var token = dict["device_token"];
            var uid = dict["uid"];
            if (!(uid instanceof String)) {
                uid = dict["pairing_code"];
            }
            var host = dict["host_display"];
            var qrSize = dict["qr_size"];
            var qrBits = dict["qr_bits"];

            if (token instanceof String && uid instanceof String) {
                Storage.setValue(KEY_TOKEN, token);
                Storage.setValue(KEY_UID, uid);
                if (host instanceof String) {
                    Storage.setValue(KEY_HOST, host);
                }
                if (qrSize instanceof Number && qrBits instanceof String) {
                    Storage.setValue(KEY_PAIR_QR_SIZE, qrSize);
                    Storage.setValue(KEY_PAIR_QR_BITS, qrBits);
                }
                if (_pairCallback != null) {
                    _pairCallback.invoke(true, uid as String);
                }
                return;
            }
        }
        if (responseCode == 401) {
            resetPairing();
        }
        if (_pairCallback != null) {
            _pairCallback.invoke(false, "Net err: " + responseCode.toString());
        }
    }

    function syncCards(callback as Method(ok as Boolean, message as String) as Void) as Void {
        _syncCallback = callback;
        var token = getDeviceToken();
        if (token == null) {
            if (_syncCallback != null) {
                _syncCallback.invoke(false, "Not paired");
            }
            return;
        }
        // Flush any queued offline card usage before pulling latest server order
        flushUsageQueue();
        var url = getServerUrl() + "/api/watch/cards?token=" + token;
        var options = {
            :method => Communications.HTTP_REQUEST_METHOD_GET,
            :responseType => Communications.HTTP_RESPONSE_CONTENT_TYPE_JSON
        };
        Communications.makeWebRequest(url, null, options, method(:onSyncResponse));
    }

    function onSyncResponse(responseCode as Number, data as Dictionary or String or Null) as Void {
        if (responseCode == 200 && data instanceof Dictionary) {
            var dict = data as Dictionary;
            var paired = dict["paired"];
            var uid = dict["uid"];
            var cards = dict["cards"];
            var actions = dict["pending_actions"];
            var pro = dict["is_pro"];
            var ver = dict["version"];
            var sortMode = dict["sort_mode"];

            if (paired instanceof Boolean) {
                Storage.setValue(KEY_PAIRED, paired);
            }
            if (sortMode instanceof String) {
                Storage.setValue(KEY_SORT_MODE, sortMode);
            }
            if (uid instanceof String) {
                var prevUid = getUid();
                if (prevUid != null && !prevUid.equals(uid as String)) {
                    // UID was rotated: force re-fetching pairing QR next time
                    Storage.deleteValue(KEY_PAIR_QR_SIZE);
                    Storage.deleteValue(KEY_PAIR_QR_BITS);
                }
                Storage.setValue(KEY_UID, uid);
            }
            if (pro instanceof Boolean) {
                Storage.setValue(KEY_IS_PRO, pro);
            }
            if (ver instanceof Number) {
                Storage.setValue(KEY_SYNC_VER, ver);
            }
            if (cards instanceof Array) {
                Storage.setValue(KEY_CARDS, cards);
            }
            if (actions instanceof Array) {
                Storage.setValue(KEY_PENDING_ACTIONS, actions);
            } else {
                Storage.deleteValue(KEY_PENDING_ACTIONS);
            }
            if (_syncCallback != null) {
                var msg = (paired instanceof Boolean && !(paired as Boolean)) ? "Scan QR" : "Synced";
                _syncCallback.invoke(true, msg);
            }
            return;
        }
        if (responseCode == 401) {
            resetPairing();
        }
        if (_syncCallback != null) {
            _syncCallback.invoke(false, "Sync err: " + responseCode.toString());
        }
    }

    function confirmAction(
        actionUid as String,
        decision as String,
        callback as Method(ok as Boolean, message as String) as Void
    ) as Void {
        _actionCallback = callback;
        var token = getDeviceToken();
        if (token == null) {
            if (_actionCallback != null) {
                _actionCallback.invoke(false, "Not paired");
            }
            return;
        }
        var url = getServerUrl() + "/api/watch/actions/" + actionUid + "/confirm?token=" + token;
        var params = {
            "decision" => decision
        };
        var options = {
            :method => Communications.HTTP_REQUEST_METHOD_POST,
            :headers => {
                "Content-Type" => Communications.REQUEST_CONTENT_TYPE_JSON
            },
            :responseType => Communications.HTTP_RESPONSE_CONTENT_TYPE_JSON
        };
        Communications.makeWebRequest(url, params, options, method(:onActionConfirmResponse));
    }

    function onActionConfirmResponse(responseCode as Number, data as Dictionary or String or Null) as Void {
        if (responseCode == 200 && data instanceof Dictionary) {
            var dict = data as Dictionary;
            var newUid = dict["new_uid"];
            if (newUid instanceof String) {
                Storage.setValue(KEY_UID, newUid);
                Storage.deleteValue(KEY_PAIR_QR_SIZE);
                Storage.deleteValue(KEY_PAIR_QR_BITS);
            }
            if (_actionCallback != null) {
                _actionCallback.invoke(true, "Done");
            }
            return;
        }
        if (_actionCallback != null) {
            _actionCallback.invoke(false, "Err: " + responseCode.toString());
        }
    }
}
