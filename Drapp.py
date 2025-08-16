import os
import sys
import ctypes
from PySide6.QtWidgets import QApplication, QWidget, QPushButton
from PySide6.QtCore    import Qt, QPoint, QPointF, QRect, QTimer, QElapsedTimer, QEvent
from PySide6.QtGui     import (
    QPainter, QPen, QColor, QImage, QCursor, QPixmap, QRegion, QFont,
    QIcon, QTabletEvent, QPainterPath
)

# =========================================
# App metadata & icon (Windows taskbar)
# =========================================
VERSION      = "0.3.3"  # fix: smoothing first-segment dirty rect + robustness
APP_ID       = "Marcelo.Drapp.0.3.3"
ICON_FILE    = "drapp.ico"

def resource_path(rel_path: str) -> str:
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, rel_path)
    return os.path.join(os.path.abspath(os.path.dirname(__file__)), rel_path)

# =========================================
# User-tunable defaults
# =========================================
DEBUG = False
COMPACT_UI = True

# Stroke smoothing params
SMOOTHING_ENABLED   = True    # turn off if you prefer raw segments
SMOOTHING_METHOD    = "bezier"  # "bezier" or "none"
COALESCE_RATIO      = 0.16    # smaller = more points (smoother), bigger = lighter
STROKE_AA_ON = False       # THIS IS NOT WORKING KEEP AS IS
USE_HIGH_QUALITY_AA = False  # THIS IS NOT WORKING KEEP AS IS

# Colors
COLOR_RED    = QColor(255,   0,  70)
COLOR_YELLOW = QColor(255, 255,   0)
COLOR_GREEN  = QColor(0,   255, 100)
COLOR_BLUE   = QColor( 50, 100, 255)
COLOR_ORANGE = QColor(255, 165,   0)
COLOR_WHITE  = QColor(255, 255, 255)
COLOR_BLACK  = QColor(0,     0,   0)
COLOR_GRAY80 = QColor(255, 255, 255, 204)

# Defaults
DEFAULT_START_COLOR = COLOR_RED
DEFAULT_START_BRUSH = 5  # preset 7

# Brush limits/presets
BRUSH_MIN      = 2
BRUSH_MAX      = 40
BRUSH_PRESET_6 = 2
BRUSH_PRESET_7 = 5
BRUSH_PRESET_8 = 12

MAX_UNDO = 50  # undo cap

# UI dims
if COMPACT_UI:
    BUTTON_W, BUTTON_H, M = 36, 36, 5
    FONT_SIZE             = 18
else:
    BUTTON_W, BUTTON_H, M = 96, 38, 10
    FONT_SIZE             = 16
BASE_H = BUTTON_H + 2*M
BASE_W = 3*(BUTTON_W + M) + M

# ---------- Blocker ----------
class BlockerLayer(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self.ui_rect      = QRect()
        self.magenta_mode = False

    def set_ui_rect(self, r: QRect):
        self.ui_rect = r
        full = QRegion(self.rect())
        if self.magenta_mode:
            self.clearMask()
        else:
            hole = QRegion(r)
            self.setMask(full.subtracted(hole))

    def toggle_magenta(self):
        self.magenta_mode = not self.magenta_mode
        if self.magenta_mode:
            self.clearMask()
        else:
            self.set_ui_rect(self.ui_rect)
        self.update()

    def enable(self):
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self.showFullScreen()
        self.raise_()

    def disable(self):
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.hide()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(255,0,255,255) if self.magenta_mode else QColor(0,0,0,3))
        p.end()

# ---------- Paint Layer ----------
class PaintLayer(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)

        self.image       = None
        self.left_down   = False
        self.brush       = DEFAULT_START_BRUSH
        self.color       = DEFAULT_START_COLOR
        self.last_pt     = QPoint()
        self.ui_bar      = None
        self.undo_stack  = []
        self.ui_rect     = QRect()
        self.help_active = False

        # Eraser state
        self.erasing_key  = False
        self.erasing_rbtn = False
        self.erasing      = False  # computed

        # Perf
        self.stroke_painter = None
        self.dirty_rect     = QRect()
        self.fps_timer      = QElapsedTimer(); self.fps_timer.start()
        self.min_frame_ns   = int(1e9 / 240.0)
        self.move_threshold = max(1, int(self.brush * COALESCE_RATIO))

        # Tablet
        self.is_tablet_active = False

        # Smoothing
        self.prev_mid = None  # QPointF | None

    # ---- Utils ----
    def _effective_update(self):
        new_state = (self.erasing_key or self.erasing_rbtn)
        if new_state != self.erasing:
            self.erasing = new_state
            self._apply_painter_mode()
            self.setCursor(self._make_cursor())
        else:
            self._apply_painter_mode()

    def _apply_painter_mode(self):
        if self.stroke_painter is None:
            return
        if self.erasing:
            self.stroke_painter.setCompositionMode(QPainter.CompositionMode_Clear)
        else:
            self.stroke_painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
        if STROKE_AA_ON:
            self.stroke_painter.setRenderHint(QPainter.Antialiasing, True)
            self.stroke_painter.setRenderHint(QPainter.HighQualityAntialiasing, True)
        else:
            self.stroke_painter.setRenderHint(QPainter.Antialiasing, False)
        self.stroke_painter.setPen(self._make_pen())

    def _make_pen(self) -> QPen:
        if self.erasing:
            return QPen(QColor(0,0,0,0), self.brush, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        return QPen(self.color, self.brush, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

    # ---- Stroke lifecycle ----
    def _start_stroke(self, pt: QPoint):
        if self.image:
            self.undo_stack.append(self.image.copy())
            if len(self.undo_stack) > MAX_UNDO:
                self.undo_stack.pop(0)
        self.left_down = True
        self.last_pt   = pt
        self.prev_mid  = None

        self.stroke_painter = QPainter(self.image)
        self._apply_painter_mode()

        # Seed point + dirty
        self.stroke_painter.drawPoint(self.last_pt)
        r = self.brush // 2 + 2
        self.dirty_rect = QRect(self.last_pt.x()-r, self.last_pt.y()-r, 2*r, 2*r)
        self.update(self.dirty_rect)

    def _expand_dirty_for_line(self, a: QPoint, b: QPoint, pad: int):
        rect = QRect(min(a.x(), b.x())-pad, min(a.y(), b.y())-pad,
                     abs(a.x()-b.x()) + 2*pad, abs(a.y()-b.y()) + 2*pad)
        self.dirty_rect = self.dirty_rect.united(rect)

    def _draw_segment_line(self, a: QPoint, b: QPoint):
        self.stroke_painter.drawLine(a, b)
        r = self.brush // 2 + 2
        self._expand_dirty_for_line(a, b, r)

    def _draw_segment_bezier(self, cur_pt: QPoint):
        # Bézier por midpoint com controle em last_pt
        mid = QPointF((self.last_pt.x() + cur_pt.x()) * 0.5,
                      (self.last_pt.y() + cur_pt.y()) * 0.5)
        path = QPainterPath()
        if self.prev_mid is None:
            # Primeira passada: ainda desenhe algo visível e expanda dirty
            path.moveTo(self.last_pt)
            path.lineTo(cur_pt)
            self.stroke_painter.drawPath(path)
            pad = self.brush // 2 + 3
            self._expand_dirty_for_line(self.last_pt, cur_pt, pad)
            self.prev_mid = mid
            return

        path.moveTo(self.prev_mid)
        path.quadTo(QPointF(self.last_pt), mid)
        self.stroke_painter.drawPath(path)

        # dirty entre prev_mid e mid
        pad = self.brush // 2 + 3
        rect = QRect(int(min(self.prev_mid.x(), mid.x()) - pad),
                     int(min(self.prev_mid.y(), mid.y()) - pad),
                     int(abs(self.prev_mid.x() - mid.x()) + 2*pad),
                     int(abs(self.prev_mid.y() - mid.y()) + 2*pad))
        self.dirty_rect = self.dirty_rect.united(rect)
        self.prev_mid = mid

    def _draw_to(self, pt: QPoint):
        if (pt - self.last_pt).manhattanLength() < self.move_threshold:
            return
        if self.fps_timer.nsecsElapsed() < self.min_frame_ns:
            return

        self._apply_painter_mode()

        if SMOOTHING_ENABLED and SMOOTHING_METHOD == "bezier":
            self._draw_segment_bezier(pt)
        else:
            self._draw_segment_line(self.last_pt, pt)

        self.last_pt = pt
        self.update(self.dirty_rect)
        # “tail” pequeno
        tail = self.brush // 2 + 2
        self.dirty_rect = QRect(pt.x()-tail, pt.y()-tail, 2*tail, 2*tail)
        self.fps_timer.restart()

    def _end_stroke(self):
        self.left_down = False
        if not self.dirty_rect.isNull():
            self.update(self.dirty_rect)
        if self.stroke_painter is not None:
            self.stroke_painter.end()
            self.stroke_painter = None
        self.is_tablet_active = False
        self.prev_mid = None

    # ---- Qt events ----
    def resizeEvent(self, ev):
        sz = self.size()
        if self.image is None or self.image.size() != sz:
            new_img = QImage(sz, QImage.Format_ARGB32_Premultiplied)
            new_img.fill(Qt.transparent)
            if self.image:
                p = QPainter(new_img); p.drawImage(0,0,self.image); p.end()
            self.image = new_img
        super().resizeEvent(ev)

    def paintEvent(self, _):
        if not self.image:
            return
        p = QPainter(self)
        p.drawImage(0,0,self.image)
        if self.help_active:
            p.fillRect(self.rect(), QColor(0,0,0,180))
            box_w, box_h = 540, 340
            x = (self.width()-box_w)//2; y = (self.height()-box_h)//2
            r = QRect(x,y,box_w,box_h)
            p.setBrush(QColor(0,0,0,200)); p.setPen(Qt.NoPen); p.drawRect(r)
            tx, ty = x+20, y+20
            bold = QFont('Sans',14); bold.setBold(True)
            p.setFont(bold); p.setPen(QColor(255,255,255))
            p.drawText(tx,ty,f"Drapp version {VERSION}"); ty+=24
            p.drawText(tx,ty,"Made by MarceloSouza - 2025 - @msouza3d"); ty+=32
            p.setFont(QFont('Sans',12)); p.setPen(QColor(255,255,255))
            p.drawText(tx,ty,"Shortcuts:"); ty+=24
            shortcuts = [
                ("ESC", "Exit paint mode"),
                ("W", "Wipe layer"),
                ("E (hold)", "Erase mode"),
                ("Right Click (hold)", "Temporary Eraser"),
                ("Mouse Wheel", "Adjust brush size"),
                ("1-5", "Colors: red, yellow, green, blue, orange"),
                ("9/0", "Colors: white / black"),
                ("6-8", "Brush presets: 2 / 5 / 12 px"),
                ("[ / ]", "Decrease / Increase brush"),
                ("B", "Toggle magenta overlay"),
                ("P", "Toggle paint/idle"),
                ("Ctrl+Z", "Undo last stroke"),
                ("X", "Close app"),
                ("H", "Show help"),
            ]
            for key, desc in shortcuts:
                p.setFont(bold); p.setPen(QColor(255,255,255)); p.drawText(tx,ty,key)
                w = p.fontMetrics().horizontalAdvance(key)+10
                p.setFont(QFont('Sans',12)); p.setPen(COLOR_GRAY80)
                p.drawText(tx+w,ty,desc); ty+=24
        p.end()

    def set_ui_rect(self, r: QRect):
        full = QRegion(self.rect()); hole = QRegion(r)
        self.setMask(full.subtracted(hole))

    def enable(self):
        self.showFullScreen(); self.raise_(); self.activateWindow(); self.setFocus(Qt.ActiveWindowFocusReason)
        self.grabMouse(); self.grabKeyboard()
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self.setCursor(self._make_cursor())
        if DEBUG: self.draw_test_circle()

    def disable(self):
        self.releaseMouse(); self.releaseKeyboard()
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.hide(); self.unsetCursor()

    # ---- Mouse ----
    def mousePressEvent(self, e):
        if self.help_active:
            return
        if e.button() in (Qt.LeftButton, Qt.RightButton):
            if e.button() == Qt.RightButton:
                self.erasing_rbtn = True
                self._effective_update()
            self.raise_(); self.activateWindow(); self.setFocus(Qt.ActiveWindowFocusReason)
            self._start_stroke(e.position().toPoint())

    def mouseMoveEvent(self, e):
        if self.help_active or not self.left_down or self.stroke_painter is None:
            return
        if self.is_tablet_active:
            return
        self._draw_to(e.position().toPoint())

    def mouseReleaseEvent(self, e):
        if e.button() in (Qt.LeftButton, Qt.RightButton):
            self._end_stroke()
            if e.button() == Qt.RightButton:
                self.erasing_rbtn = False
                self._effective_update()

    def wheelEvent(self, e):
        delta = e.angleDelta().y()
        step  = 1 if abs(delta) < 120 else int(round(abs(delta)/120.0))
        if delta > 0:
            self.brush = min(BRUSH_MAX, self.brush + step)
        elif delta < 0:
            self.brush = max(BRUSH_MIN, self.brush - step)
        self.move_threshold = max(1, int(self.brush * COALESCE_RATIO))
        self.setCursor(self._make_cursor())
        self._apply_painter_mode()
        e.accept()

    # ---- Tablet ----
    def tabletEvent(self, e: QTabletEvent):
        t = e.type()
        if t == QEvent.TabletPress:
            self.is_tablet_active = True
            self._start_stroke(e.position().toPoint())
            e.accept(); return
        elif t == QEvent.TabletMove:
            if self.left_down and self.stroke_painter is not None:
                self._draw_to(e.position().toPoint())
            e.accept(); return
        elif t == QEvent.TabletRelease:
            self._end_stroke()
            e.accept(); return
        super().tabletEvent(e)

    # ---- Keyboard ----
    def keyPressEvent(self, e):
        key, mods = e.key(), e.modifiers()
        if key == Qt.Key_H:
            self.help_active = True; self.update(); return
        if self.help_active:
            return
        if key == Qt.Key_Escape and self.ui_bar and self.ui_bar.paint_mode:
            self.ui_bar.toggle_paint(); return
        if key == Qt.Key_W:
            self.image.fill(Qt.transparent); self.update(); return
        if (mods & Qt.ControlModifier) and key == Qt.Key_Z:
            if self.undo_stack:
                self.image = self.undo_stack.pop()
                self.update()
            return
        if key == Qt.Key_E:
            self.erasing_key = True
            self._effective_update()
        elif key in (Qt.Key_1,Qt.Key_2,Qt.Key_3,Qt.Key_4,Qt.Key_5,Qt.Key_9,Qt.Key_0):
            mapping = {
                Qt.Key_1: COLOR_RED,    Qt.Key_2: COLOR_YELLOW,
                Qt.Key_3: COLOR_GREEN,  Qt.Key_4: COLOR_BLUE,
                Qt.Key_5: COLOR_ORANGE, Qt.Key_9: COLOR_WHITE,
                Qt.Key_0: COLOR_BLACK
            }
            self.color = mapping[key]
            self._apply_painter_mode()
        elif key in (Qt.Key_6,Qt.Key_7,Qt.Key_8):
            presets = {Qt.Key_6:BRUSH_PRESET_6, Qt.Key_7:BRUSH_PRESET_7, Qt.Key_8:BRUSH_PRESET_8}
            self.brush = presets[key]
            self.move_threshold = max(1, int(self.brush * COALESCE_RATIO))
            self.setCursor(self._make_cursor()); self._apply_painter_mode()
        elif key == Qt.Key_BracketLeft:
            self.brush = max(BRUSH_MIN, self.brush - 1)
            self.move_threshold = max(1, int(self.brush * COALESCE_RATIO))
            self.setCursor(self._make_cursor()); self._apply_painter_mode()
        elif key == Qt.Key_BracketRight:
            self.brush = min(BRUSH_MAX, self.brush + 1)
            self.move_threshold = max(1, int(self.brush * COALESCE_RATIO))
            self.setCursor(self._make_cursor()); self._apply_painter_mode()
        elif key == Qt.Key_B and self.ui_bar and self.ui_bar.paint_mode:
            self.ui_bar.blocker.toggle_magenta()
        elif key == Qt.Key_P and self.ui_bar:
            self.ui_bar.toggle_paint()
        elif key == Qt.Key_X:
            QApplication.quit()
        elif (mods & Qt.ShiftModifier) and key in (Qt.Key_1,Qt.Key_2,Qt.Key_3):
            idx = {Qt.Key_1:0, Qt.Key_2:1, Qt.Key_3:2}[key]
            screens = QApplication.instance().screens()
            if 0 <= idx < len(screens):
                geom = screens[idx].geometry()
                self.ui_bar.blocker.setGeometry(geom)
                self.ui_bar.paint.setGeometry(geom)
        self.setCursor(self._make_cursor())

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_H:
            self.help_active = False; self.update(); return
        if e.key() == Qt.Key_E:
            self.erasing_key = False
            self._effective_update()

    # ---- Cursor/debug ----
    def _make_cursor(self):
        size = self.brush
        pix  = QPixmap(size+2, size+2); pix.fill(Qt.transparent)
        p    = QPainter(pix); p.setRenderHint(QPainter.Antialiasing)
        pen  = QPen(QColor(200,200,200,180),2) if self.erasing else QPen(self.color,2)
        p.setPen(pen); p.drawEllipse(1,1,size,size); p.end()
        return QCursor(pix)

    def draw_test_circle(self):
        if not self.image: return
        p = QPainter(self.image)
        p.setPen(QPen(self.color, self.brush, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        cx, cy = self.image.width()//2, self.image.height()//2
        r = min(self.image.width(), self.image.height())//4
        p.drawEllipse(QPoint(cx,cy), r, r); p.end()
        self.update()

# ---------- UI bar ----------
class UIBar(QWidget):
    def __init__(self, blocker: BlockerLayer, paint: PaintLayer):
        super().__init__()
        self.blocker, self.paint = blocker, paint
        self.paint.ui_bar = self

        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.resize(BASE_W, BASE_H); self.move(60, 60)
        self.paint_mode = False
        self.dragging   = False

        self.btn_p = QPushButton("I", self)
        self.btn_w = QPushButton("W" if COMPACT_UI else "WIPE", self)
        self.btn_x = QPushButton("X" if COMPACT_UI else "CLOSE", self)

        self.btn_p.setCheckable(True)
        self.btn_p.setGeometry(M, M, BUTTON_W, BUTTON_H)
        self.btn_w.setGeometry(2*M + BUTTON_W, M, BUTTON_W, BUTTON_H)
        self.btn_x.setGeometry(3*M + 2*BUTTON_W, M, BUTTON_W, BUTTON_H)

        self.btn_p.clicked.connect(self.toggle_paint)
        self.btn_w.clicked.connect(self.clear_canvas)
        self.btn_x.clicked.connect(self.close_app)

        self.set_fonts(); self.update_buttons()
        self.toggle_paint()
        self.show(); self.raise_(); self.update_hole()

    def set_fonts(self):
        for b in (self.btn_p, self.btn_w, self.btn_x):
            f=b.font(); f.setPointSize(FONT_SIZE); f.setBold(True); b.setFont(f)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setBrush(QColor(30,30,30,51)); p.setPen(Qt.NoPen)
        p.drawRoundedRect(0,0,self.width(),BASE_H,BUTTON_H//2,BUTTON_H//2)
        p.end()

    def toggle_paint(self):
        self.paint_mode = not self.paint_mode
        self.btn_p.setText("P" if self.paint_mode else "I")
        if self.paint_mode:
            self.btn_w.hide(); self.btn_x.hide(); self.resize(BUTTON_W + 2*M, BASE_H)
            self.blocker.enable(); self.paint.enable()
        else:
            self.btn_w.show(); self.btn_x.show(); self.resize(BASE_W, BASE_H)
            self.blocker.disable(); self.paint.disable()
        self.update_buttons(); self.raise_(); self.update_hole()

    def update_buttons(self):
        cor="20,180,90,0.96" if self.paint_mode else "30,130,220,0.95"
        self.btn_p.setStyleSheet(f"background:rgba({cor});color:white;border-radius:{BUTTON_H//2}px;")
        self.btn_w.setStyleSheet(f"background:rgba(70,70,70,0.90);color:white;border-radius:{BUTTON_H//2}px;")
        self.btn_x.setStyleSheet(f"background:rgba(220,30,30,0.92);color:white;border-radius:{BUTTON_H//2}px;")

    def clear_canvas(self):
        if not self.paint_mode:
            self.paint.enable()
            QTimer.singleShot(200, lambda: (self.paint.image.fill(Qt.transparent),
                                            self.paint.update(), self.paint.disable()))
        else:
            self.paint.image.fill(Qt.transparent); self.paint.update()

    def close_app(self): QApplication.quit()

    def mousePressEvent(self, e):
        if e.button()==Qt.LeftButton:
            self.raise_(); self.activateWindow(); self.dragging=True; self.drag_off=e.position().toPoint()

    def mouseMoveEvent(self, e):
        if self.dragging:
            novo=self.pos()+(e.position().toPoint()-self.drag_off)
            self.move(novo); self.update_hole()

    def mouseReleaseEvent(self, e):
        if e.button()==Qt.LeftButton: self.dragging=False

    def update_hole(self):
        self.blocker.set_ui_rect(self.geometry())
        self.paint.set_ui_rect(self.geometry())

# ---------- Main ----------
if __name__ == '__main__':
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass

    app = QApplication(sys.argv)

    icon_path = resource_path(ICON_FILE)
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    screens = app.screens()
    idx = 0
    if len(sys.argv)>1:
        try:
            i=int(sys.argv[1])
            if 0<=i<len(screens): idx=i
        except: pass
    geom = screens[idx].geometry()

    blocker = BlockerLayer()
    paint   = PaintLayer()
    blocker.setGeometry(geom)
    paint.setGeometry(geom)

    bar = UIBar(blocker, paint)
    if os.path.exists(icon_path):
        bar.setWindowIcon(QIcon(icon_path))

    sys.exit(app.exec())
