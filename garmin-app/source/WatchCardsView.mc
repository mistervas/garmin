import Toybox.Attention;
import Toybox.Graphics;
import Toybox.Lang;
import Toybox.Timer;
import Toybox.WatchUi;

class WatchCardsView extends WatchUi.View {
    enum ViewMode {
        MODE_CARDS,
        MODE_CHOOSE_LOYALTY,
        MODE_SCAN,
        MODE_CONFIRM_ACTION
    }

    private var _api as ApiService;
    private var _mode as ViewMode = MODE_CARDS;
    private var _cards as Array<Dictionary> = [] as Array<Dictionary>;
    private var _filteredCards as Array<Dictionary> or Null = null;
    private var _searchQuery as String = "";
    private var _pendingActions as Array<Dictionary> = [] as Array<Dictionary>;
    // Index 0 = "+ Choose Loyalty", Index 1..N = visible cards[0..N-1]
    private var _cursor as Number = 0;
    private var _scrollOffset as Number = 0;
    private var _scanCardIndex as Number = 0;
    private var _statusMsg as String = "";
    private var _busy as Boolean = false;
    private var _pollTimer as Timer.Timer or Null = null;
    private var _initialVersion as Number = 0;

    private var _rowHitboxes as Array<Dictionary> = [] as Array<Dictionary>;
    private var _searchHitbox as Dictionary or Null = null;
    private var _confirmApproveBox as Dictionary or Null = null;
    private var _confirmRejectBox as Dictionary or Null = null;

    function initialize(api as ApiService) {
        View.initialize();
        _api = api;
        _cards = _api.getCachedCards();
        _pendingActions = _api.getPendingActions();
        _cursor = (_cards.size() > 0) ? 1 : 0;
        _mode = (_pendingActions.size() > 0) ? MODE_CONFIRM_ACTION : MODE_CARDS;
    }

    function onShow() as Void {
        if (_api.getDeviceToken() != null && _mode == MODE_CARDS) {
            refreshFromServer();
        }
    }

    function onHide() as Void {
        stopPollTimer();
    }

    function getMode() as ViewMode {
        return _mode;
    }

    function getApi() as ApiService {
        return _api;
    }

    function getSearchQuery() as String {
        return _searchQuery;
    }

    function hasActiveSearch() as Boolean {
        return _filteredCards != null;
    }

    private function getVisibleCards() as Array<Dictionary> {
        if (_filteredCards != null) {
            return _filteredCards as Array<Dictionary>;
        }
        return _cards;
    }

    function applySearchQuery(query as String) as Void {
        _searchQuery = query;
        var q = query.toLower();
        if (q.length() == 0) {
            _filteredCards = null;
            _cursor = (_cards.size() > 0) ? 1 : 0;
            _scrollOffset = 0;
            WatchUi.requestUpdate();
            return;
        }
        var exact = [] as Array<Dictionary>;
        var prefix = [] as Array<Dictionary>;
        var substr = [] as Array<Dictionary>;
        for (var i = 0; i < _cards.size(); i++) {
            var card = _cards[i];
            var rawLabel = card["label"];
            if (rawLabel instanceof String) {
                var lbl = (rawLabel as String).toLower();
                if (lbl.equals(q)) {
                    exact.add(card);
                } else {
                    var pos = lbl.find(q);
                    if (pos != null && pos == 0) {
                        prefix.add(card);
                    } else if (pos != null && pos > 0) {
                        substr.add(card);
                    }
                }
            }
        }
        var ranked = [] as Array<Dictionary>;
        for (var e = 0; e < exact.size(); e++) { ranked.add(exact[e]); }
        for (var p = 0; p < prefix.size(); p++) { ranked.add(prefix[p]); }
        for (var s = 0; s < substr.size(); s++) { ranked.add(substr[s]); }

        _filteredCards = ranked;
        _scrollOffset = 0;
        _cursor = 0;
        if (ranked.size() == 1) {
            // Instant open when a unique card matches (e.g., typing "ik" -> IKEA)
            openScanAt(0);
            return;
        }
        WatchUi.requestUpdate();
    }

    function clearSearch() as Void {
        _searchQuery = "";
        _filteredCards = null;
        _scrollOffset = 0;
        _cursor = (_cards.size() > 0) ? 1 : 0;
        WatchUi.requestUpdate();
    }

    function openChooseLoyalty() as Void {
        if (_busy) {
            return;
        }
        _mode = MODE_CHOOSE_LOYALTY;
        _busy = true;
        _initialVersion = _api.getSyncVersion();
        _statusMsg = "Creating QR...";
        WatchUi.requestUpdate();
        _api.startChooseLoyalty(method(:onPairDone));
    }

    function onPairDone(ok as Boolean, msg as String) as Void {
        _busy = false;
        if (ok) {
            _statusMsg = "Scan QR on phone";
            startPollTimer();
        } else {
            _statusMsg = msg;
        }
        WatchUi.requestUpdate();
    }

    function closeChooseLoyalty() as Void {
        stopPollTimer();
        _mode = MODE_CARDS;
        WatchUi.requestUpdate();
    }

    function refreshFromServer() as Void {
        if (_busy) {
            return;
        }
        _busy = true;
        _api.syncCards(method(:onSyncDone));
    }

    function onSyncDone(ok as Boolean, msg as String) as Void {
        _busy = false;
        var prevVer = _initialVersion;
        _cards = _api.getCachedCards();
        _pendingActions = _api.getPendingActions();
        var newVer = _api.getSyncVersion();
        if (_searchQuery.length() > 0) {
            applySearchQuery(_searchQuery);
        }

        if (_pendingActions.size() > 0 && _mode != MODE_SCAN) {
            stopPollTimer();
            _mode = MODE_CONFIRM_ACTION;
        } else if (_mode == MODE_CONFIRM_ACTION && _pendingActions.size() == 0) {
            _mode = MODE_CARDS;
        } else if (_mode == MODE_CHOOSE_LOYALTY && ok && (_api.isPaired() || newVer > prevVer)) {
            stopPollTimer();
            _mode = MODE_CARDS;
            _cursor = (_cards.size() > 0) ? 1 : 0;
            _scrollOffset = 0;
            _statusMsg = "";
        } else if (_cursor > _cards.size()) {
            _cursor = _cards.size();
        }
        WatchUi.requestUpdate();
    }

    function decideCurrentAction(decision as String) as Void {
        if (_busy || _pendingActions.size() == 0) {
            return;
        }
        var act = _pendingActions[0];
        var actionUid = act["action_uid"];
        if (!(actionUid instanceof String)) {
            return;
        }
        _busy = true;
        _statusMsg = "Sending...";
        WatchUi.requestUpdate();
        _api.confirmAction(actionUid as String, decision, method(:onActionDecided));
    }

    function onActionDecided(ok as Boolean, msg as String) as Void {
        _busy = false;
        _statusMsg = msg;
        refreshFromServer();
    }

    function closeConfirmMode() as Void {
        _mode = MODE_CARDS;
        WatchUi.requestUpdate();
    }

    private function startPollTimer() as Void {
        stopPollTimer();
        _pollTimer = new Timer.Timer();
        _pollTimer.start(method(:onPollTick), 3000, true);
    }

    private function stopPollTimer() as Void {
        if (_pollTimer != null) {
            _pollTimer.stop();
            _pollTimer = null;
        }
    }

    function onPollTick() as Void {
        if (_mode == MODE_CHOOSE_LOYALTY && !_busy) {
            refreshFromServer();
        } else {
            stopPollTimer();
        }
    }

    function moveDown() as Void {
        var visible = getVisibleCards();
        var total = (_filteredCards != null) ? visible.size() : (visible.size() + 1);
        if (total == 0) {
            return;
        }
        if (_cursor < total - 1) {
            _cursor += 1;
        } else {
            _cursor = 0;
        }
        ensureCursorVisible();
        WatchUi.requestUpdate();
    }

    function moveUp() as Void {
        var visible = getVisibleCards();
        var total = (_filteredCards != null) ? visible.size() : (visible.size() + 1);
        if (total == 0) {
            return;
        }
        if (_cursor > 0) {
            _cursor -= 1;
        } else {
            _cursor = total - 1;
        }
        ensureCursorVisible();
        WatchUi.requestUpdate();
    }

    private function ensureCursorVisible() as Void {
        var maxVisible = 3;
        if (_cursor < _scrollOffset) {
            _scrollOffset = _cursor;
        } else if (_cursor >= _scrollOffset + maxVisible) {
            _scrollOffset = _cursor - maxVisible + 1;
        }
    }

    function activateSelected() as Void {
        if (_filteredCards != null) {
            openScanAt(_cursor);
        } else if (_cursor == 0) {
            openChooseLoyalty();
        } else {
            openScanAt(_cursor - 1);
        }
    }

    function openScanAt(cardIdx as Number) as Void {
        var visible = getVisibleCards();
        if (cardIdx < 0 || cardIdx >= visible.size()) {
            return;
        }
        _scanCardIndex = cardIdx;
        _mode = MODE_SCAN;
        var card = visible[cardIdx];
        var cardUid = card["card_uid"];
        if (cardUid instanceof String) {
            _api.recordCardOpen(cardUid as String);
            _cards = _api.getCachedCards();
        }
        if (Attention has :backlight) {
            Attention.backlight(true);
        }
        WatchUi.requestUpdate();
    }

    function closeScanMode() as Void {
        _mode = MODE_CARDS;
        WatchUi.requestUpdate();
    }

    function handleTap(x as Number, y as Number) as Boolean {
        if (_mode == MODE_SCAN) {
            closeScanMode();
            return true;
        }
        if (_mode == MODE_CHOOSE_LOYALTY) {
            refreshFromServer();
            return true;
        }
        if (_mode == MODE_CONFIRM_ACTION) {
            if (_confirmApproveBox != null && hitBox(_confirmApproveBox, x, y)) {
                decideCurrentAction("approve");
                return true;
            }
            if (_confirmRejectBox != null && hitBox(_confirmRejectBox, x, y)) {
                decideCurrentAction("reject");
                return true;
            }
            return false;
        }
        if (_searchHitbox != null && hitBox(_searchHitbox, x, y)) {
            if (_filteredCards != null) {
                clearSearch();
            } else if (WatchUi has :TextPicker) {
                WatchUi.pushView(
                    new WatchUi.TextPicker(_searchQuery),
                    new WatchCardsSearchDelegate(self),
                    WatchUi.SLIDE_UP
                );
            }
            return true;
        }
        for (var i = 0; i < _rowHitboxes.size(); i++) {
            var hb = _rowHitboxes[i];
            var y1 = hb["y1"] as Number;
            var y2 = hb["y2"] as Number;
            if (y >= y1 && y <= y2) {
                var itemIndex = hb["index"] as Number;
                _cursor = itemIndex;
                activateSelected();
                return true;
            }
        }
        return false;
    }

    private function hitBox(box as Dictionary, x as Number, y as Number) as Boolean {
        return x >= (box["x1"] as Number)
            && x <= (box["x2"] as Number)
            && y >= (box["y1"] as Number)
            && y <= (box["y2"] as Number);
    }

    function resetAndRepair() as Void {
        _api.resetPairing();
        _cards = [] as Array<Dictionary>;
        _pendingActions = [] as Array<Dictionary>;
        _cursor = 0;
        _scrollOffset = 0;
        openChooseLoyalty();
    }

    function onUpdate(dc as Dc) as Void {
        var visible = getVisibleCards();
        if (_mode == MODE_SCAN && _scanCardIndex < visible.size()) {
            drawScanScreen(dc, visible[_scanCardIndex]);
        } else if (_mode == MODE_CONFIRM_ACTION && _pendingActions.size() > 0) {
            drawConfirmActionScreen(dc, _pendingActions[0]);
        } else if (_mode == MODE_CHOOSE_LOYALTY) {
            drawChooseLoyaltyQr(dc);
        } else {
            drawCardsList(dc);
        }
    }

    private function drawConfirmActionScreen(dc as Dc, act as Dictionary) as Void {
        var w = dc.getWidth();
        var h = dc.getHeight();
        dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_BLACK);
        dc.clear();

        var summary = (act["summary"] instanceof String) ? (act["summary"] as String) : "Confirm change";
        var code = (act["confirm_code"] instanceof String) ? (act["confirm_code"] as String) : "------";

        dc.setColor(Graphics.COLOR_YELLOW, Graphics.COLOR_TRANSPARENT);
        dc.drawText(w / 2, (h * 14) / 100, Graphics.FONT_XTINY, "CONFIRM ACTION?", Graphics.TEXT_JUSTIFY_CENTER);

        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(w / 2, (h * 27) / 100, Graphics.FONT_SMALL, summary, Graphics.TEXT_JUSTIFY_CENTER);

        dc.setColor(Graphics.COLOR_BLUE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(w / 2, (h * 43) / 100, Graphics.FONT_MEDIUM, code, Graphics.TEXT_JUSTIFY_CENTER);

        var btnY = (h * 64) / 100;
        var btnH = (h * 16) / 100;
        var btnW = (w * 34) / 100;
        var gap = (w * 6) / 100;
        var okX = (w / 2) - btnW - (gap / 2);
        var noX = (w / 2) + (gap / 2);

        _confirmApproveBox = { "x1" => okX, "x2" => okX + btnW, "y1" => btnY, "y2" => btnY + btnH };
        _confirmRejectBox = { "x1" => noX, "x2" => noX + btnW, "y1" => btnY, "y2" => btnY + btnH };

        dc.setColor(0x166534, Graphics.COLOR_TRANSPARENT);
        dc.fillRoundedRectangle(okX, btnY, btnW, btnH, 16);
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(okX + btnW / 2, btnY + btnH / 2 - 12, Graphics.FONT_SMALL, "OK", Graphics.TEXT_JUSTIFY_CENTER);

        dc.setColor(0x7F1D1D, Graphics.COLOR_TRANSPARENT);
        dc.fillRoundedRectangle(noX, btnY, btnW, btnH, 16);
        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
        dc.drawText(noX + btnW / 2, btnY + btnH / 2 - 12, Graphics.FONT_SMALL, "NO", Graphics.TEXT_JUSTIFY_CENTER);
    }

    private function drawCardsList(dc as Dc) as Void {
        var w = dc.getWidth();
        var h = dc.getHeight();
        dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_BLACK);
        dc.clear();

        _rowHitboxes = [] as Array<Dictionary>;
        var visible = getVisibleCards();
        var isSearch = (_filteredCards != null);

        dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
        var header = isSearch
            ? "SEARCH (" + visible.size().toString() + ") [CLR]"
            : ((_cards.size() > 0) ? "LOYALTY (" + _cards.size().toString() + ") · [Q]" : "WATCHCARDS");
        var headerY = (h * 7) / 100;
        dc.drawText(w / 2, headerY, Graphics.FONT_XTINY, header, Graphics.TEXT_JUSTIFY_CENTER);
        _searchHitbox = { "x1" => (w * 15) / 100, "x2" => (w * 85) / 100, "y1" => 0, "y2" => (h * 18) / 100 };

        var totalItems = isSearch ? visible.size() : (visible.size() + 1);
        var maxVisible = 3;
        var rowH = (h * 20) / 100;
        var gap = (h * 3) / 100;
        var startY = (h * 20) / 100;
        var padX = (w * 12) / 100;
        var boxW = w - (padX * 2);

        if (isSearch && totalItems == 0) {
            dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
            dc.drawText(w / 2, h / 2 - 12, Graphics.FONT_SMALL, "No match", Graphics.TEXT_JUSTIFY_CENTER);
            return;
        }

        for (var slot = 0; slot < maxVisible; slot++) {
            var itemIdx = _scrollOffset + slot;
            if (itemIdx >= totalItems) {
                break;
            }
            var y = startY + slot * (rowH + gap);
            var isSelected = (itemIdx == _cursor);

            _rowHitboxes.add({
                "y1" => y,
                "y2" => y + rowH,
                "index" => itemIdx
            });

            if (!isSearch && itemIdx == 0) {
                dc.setColor(isSelected ? Graphics.COLOR_BLUE : 0x0D2B4E, Graphics.COLOR_TRANSPARENT);
                dc.fillRoundedRectangle(padX, y, boxW, rowH, 16);
                dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
                dc.drawText(
                    w / 2,
                    y + (rowH / 2) - 14,
                    Graphics.FONT_SMALL,
                    "+ Choose Loyalty",
                    Graphics.TEXT_JUSTIFY_CENTER
                );
            } else {
                var cardIdx = isSearch ? itemIdx : (itemIdx - 1);
                var card = visible[cardIdx];
                var label = (card["label"] instanceof String) ? (card["label"] as String) : "Card";
                var symb = (card["symbology"] instanceof String) ? (card["symbology"] as String).toUpper() : "";
                var bgColor = isSelected ? 0x26324A : 0x151B28;

                dc.setColor(bgColor, Graphics.COLOR_TRANSPARENT);
                dc.fillRoundedRectangle(padX, y, boxW, rowH, 16);

                if (isSelected) {
                    dc.setColor(Graphics.COLOR_BLUE, Graphics.COLOR_TRANSPARENT);
                    dc.drawRoundedRectangle(padX, y, boxW, rowH, 16);
                }

                var accent = parseColorHex(card["color"], Graphics.COLOR_GREEN);
                dc.setColor(accent, Graphics.COLOR_TRANSPARENT);
                dc.fillRoundedRectangle(padX + 12, y + 14, 8, rowH - 28, 4);

                dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
                dc.drawText(
                    padX + 30,
                    y + (rowH / 2) - 15,
                    Graphics.FONT_SMALL,
                    label,
                    Graphics.TEXT_JUSTIFY_LEFT
                );

                dc.setColor(Graphics.COLOR_LT_GRAY, Graphics.COLOR_TRANSPARENT);
                dc.drawText(
                    padX + boxW - 14,
                    y + (rowH / 2) - 11,
                    Graphics.FONT_XTINY,
                    symb,
                    Graphics.TEXT_JUSTIFY_RIGHT
                );
            }
        }

        if (totalItems > maxVisible) {
            dc.setColor(Graphics.COLOR_DK_GRAY, Graphics.COLOR_TRANSPARENT);
            var indicator = (_cursor + 1).toString() + " / " + totalItems.toString();
            dc.drawText(w / 2, (h * 89) / 100, Graphics.FONT_XTINY, indicator, Graphics.TEXT_JUSTIFY_CENTER);
        }
    }

    private function drawChooseLoyaltyQr(dc as Dc) as Void {
        var w = dc.getWidth();
        var h = dc.getHeight();
        var qrSize = _api.getPairQrSize();
        var qrBits = _api.getPairQrBits();
        var uid = _api.getUid();

        if (qrSize > 0 && qrBits instanceof String && (qrBits as String).length() >= qrSize * qrSize) {
            dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_WHITE);
            dc.clear();

            dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_TRANSPARENT);
            dc.drawText(w / 2, (h * 7) / 100, Graphics.FONT_XTINY, "Choose Loyalty", Graphics.TEXT_JUSTIFY_CENTER);

            drawQrMatrix(dc, qrBits as String, qrSize, w, h, 56);

            var bottomLabel = (uid != null) ? ("/w/" + (uid as String)) : _statusMsg;
            dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_TRANSPARENT);
            dc.drawText(w / 2, (h * 83) / 100, Graphics.FONT_XTINY, bottomLabel, Graphics.TEXT_JUSTIFY_CENTER);
        } else {
            dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_BLACK);
            dc.clear();
            dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_TRANSPARENT);
            dc.drawText(w / 2, (h * 35) / 100, Graphics.FONT_SMALL, "Choose Loyalty", Graphics.TEXT_JUSTIFY_CENTER);
            dc.setColor(Graphics.COLOR_BLUE, Graphics.COLOR_TRANSPARENT);
            dc.drawText(w / 2, (h * 52) / 100, Graphics.FONT_XTINY, _statusMsg, Graphics.TEXT_JUSTIFY_CENTER);
        }
    }

    private function drawScanScreen(dc as Dc, card as Dictionary) as Void {
        var w = dc.getWidth();
        var h = dc.getHeight();

        dc.setColor(Graphics.COLOR_WHITE, Graphics.COLOR_WHITE);
        dc.clear();

        var fmt = (card["format"] instanceof String) ? (card["format"] as String) : "qr";
        var bits = (card["bits"] instanceof String) ? (card["bits"] as String) : "";
        var size = (card["size"] instanceof Number) ? (card["size"] as Number) : 0;
        var label = (card["label"] instanceof String) ? (card["label"] as String) : "";

        dc.setColor(Graphics.COLOR_BLACK, Graphics.COLOR_TRANSPARENT);

        if (fmt.equals("qr") && size > 0 && bits.length() >= size * size) {
            drawQrMatrix(dc, bits, size, w, h, 62);
            dc.drawText(w / 2, (h * 84) / 100, Graphics.FONT_XTINY, label, Graphics.TEXT_JUSTIFY_CENTER);
        } else if (bits.length() > 0) {
            var maxW = (w * 84) / 100;
            var numBars = bits.length();
            var barW = maxW / numBars;
            if (barW < 1) {
                barW = 1;
            }
            var totalW = barW * numBars;
            var startX = (w - totalW) / 2;
            var barH = (h * 36) / 100;
            var startY = (h - barH) / 2;

            var bitChars = bits.toCharArray();
            for (var i = 0; i < numBars; i++) {
                if (bitChars[i] == '1') {
                    dc.fillRectangle(startX + i * barW, startY, barW, barH);
                }
            }
            dc.drawText(w / 2, startY + barH + 10, Graphics.FONT_XTINY, label, Graphics.TEXT_JUSTIFY_CENTER);
        }
    }

    private function drawQrMatrix(
        dc as Dc,
        bits as String,
        size as Number,
        w as Number,
        h as Number,
        pct as Number
    ) as Void {
        var minSide = (w < h) ? w : h;
        var safeBox = (minSide * pct) / 100;
        var cell = safeBox / size;
        if (cell < 1) {
            cell = 1;
        }
        var drawn = cell * size;
        var startX = (w - drawn) / 2;
        var startY = (h - drawn) / 2;

        var bitChars = bits.toCharArray();
        for (var r = 0; r < size; r++) {
            var rowOffset = r * size;
            var y = startY + r * cell;
            for (var c = 0; c < size; c++) {
                if (bitChars[rowOffset + c] == '1') {
                    dc.fillRectangle(startX + c * cell, y, cell, cell);
                }
            }
        }
    }

    private function parseColorHex(raw as Object or Null, fallback as Number) as Number {
        if (!(raw instanceof String)) {
            return fallback;
        }
        var s = raw as String;
        if (s.length() == 7) {
            var prefix = s.substring(0, 1);
            var hexPart = s.substring(1, 7);
            if (prefix != null && prefix.equals("#") && hexPart != null) {
                var num = hexPart.toNumberWithBase(16);
                if (num != null) {
                    return num;
                }
            }
        }
        return fallback;
    }
}
