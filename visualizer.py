import ctypes
import socket
import sys
import csv
import time

# capture.py records physical pixels, so this window must not be DPI-scaled
# either. Has to happen before pygame creates its window.
if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass

import pygame

SCALE_FACTOR = 0.25
TRAIL_DURATION_SEC = 5.0
TRAIL_LINE_WIDTH = 2

BG_NAVY     = (10, 15, 30)
BORDER_BLUE = (50, 70, 100)
DOT_CYAN    = (0, 210, 255)
TRAIL_RED   = (255, 60, 60)


def load_replay_data(filepath):
    """Load a logged CSV session into a list of (x, y, timestamp) tuples."""
    points = []
    with open(filepath, "r", newline="") as f:
        reader = csv.reader(f)
        next(reader)  # skip header
        for row in reader:
            x, y, ts = int(row[0]), int(row[1]), float(row[2])
            points.append((x, y, ts))
    return points


def desktop_bounds():
    """(left, top, width, height) of the whole desktop across all monitors."""
    if sys.platform == "win32":
        gsm = ctypes.windll.user32.GetSystemMetrics
        return gsm(76), gsm(77), gsm(78), gsm(79)
    info = pygame.display.Info()
    return 0, 0, info.current_w, info.current_h


def main():
    replay_mode = len(sys.argv) > 1
    replay_points = []
    replay_index = 0
    replay_start_wall = None
    replay_start_recorded = None

    if replay_mode:
        replay_path = sys.argv[1]
        replay_points = load_replay_data(replay_path)
        if not replay_points:
            print(f"[ERROR] No data found in {replay_path}")
            return
        print(f"Replaying {len(replay_points)} points from {replay_path}")

    pygame.init()

    screen_x, screen_y, screen_w, screen_h = desktop_bounds()

    win_w = int(screen_w * SCALE_FACTOR)
    win_h = int(screen_h * SCALE_FACTOR)

    screen = pygame.display.set_mode((win_w, win_h))
    caption = "Replay Mode" if replay_mode else "Live Mode"
    pygame.display.set_caption(f"Screen Replica + Cursor Trail ({win_w}x{win_h}) [{caption}]")
    clock = pygame.time.Clock()

    sock = None
    if not replay_mode:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 9999))
        sock.setblocking(False)

    path_history = []

    print(f"Visualizer running with {TRAIL_DURATION_SEC}s trail duration.")

    running = True
    while running:
        current_time = time.time()

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False

        if replay_mode:
            # First point sets the reference between recorded time and real time
            if replay_start_wall is None and replay_points:
                replay_start_wall = current_time
                replay_start_recorded = replay_points[0][2]

            # Release any points whose recorded time has "arrived"
            assert replay_start_wall is not None
            elapsed_wall = current_time - replay_start_wall
            while (replay_index < len(replay_points) and
                   (replay_points[replay_index][2] - replay_start_recorded) <= elapsed_wall):
                raw_x, raw_y, ts = replay_points[replay_index]
                scaled_x = int((raw_x - screen_x) * (win_w / screen_w))
                scaled_y = int((raw_y - screen_y) * (win_h / screen_h))
                path_history.append((scaled_x, scaled_y, current_time))
                replay_index += 1

            if replay_index >= len(replay_points) and not path_history:
                print("Replay finished.")
                running = False

        else:
            assert sock is not None
            while True:
                try:
                    data, _ = sock.recvfrom(1024)
                    raw_x, raw_y, sent_time = data.decode('utf-8').split(',')
                    raw_x, raw_y, sent_time = int(raw_x), int(raw_y), float(sent_time)

                    scaled_x = int((raw_x - screen_x) * (win_w / screen_w))
                    scaled_y = int((raw_y - screen_y) * (win_h / screen_h))

                    path_history.append((scaled_x, scaled_y, sent_time))
                except BlockingIOError:
                    break
                except (ValueError, UnicodeDecodeError):
                    pass

        # Purge coordinates older than TRAIL_DURATION_SEC
        path_history = [
            point for point in path_history
            if (current_time - point[2]) <= TRAIL_DURATION_SEC
        ]

        screen.fill(BG_NAVY)
        pygame.draw.rect(screen, BORDER_BLUE, (0, 0, win_w, win_h), width=2)

        trail_surface = pygame.Surface((win_w, win_h), pygame.SRCALPHA)

        if len(path_history) >= 2:
            for i in range(len(path_history) - 1):
                p1, p2 = path_history[i], path_history[i + 1]
                age = current_time - p1[2]
                alpha_val = max(0, 255 - int((age / TRAIL_DURATION_SEC) * 255))
                color_with_alpha = (*TRAIL_RED, alpha_val)
                pygame.draw.line(
                    trail_surface,
                    color_with_alpha,
                    (p1[0], p1[1]),
                    (p2[0], p2[1]),
                    TRAIL_LINE_WIDTH
                )

        screen.blit(trail_surface, (0, 0))

        if path_history:
            head_pos = (path_history[-1][0], path_history[-1][1])
            pygame.draw.circle(screen, DOT_CYAN, head_pos, radius=4)

        pygame.display.flip()
        clock.tick(60)

    pygame.quit()
    if sock:
        sock.close()


if __name__ == "__main__":
    main()