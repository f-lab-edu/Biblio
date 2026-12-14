"""Plot paired one-second samples on common axes, including the no-input drain."""
import argparse
import json
from collections import defaultdict

import matplotlib
import numpy as np

matplotlib.use("Agg")
from matplotlib import font_manager as fonts, pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import MaxNLocator

from .calibrate import BASE
from .compare_series import MIB
from .compare_stats import STARTUP, compare_distributions, metrics_for_run

BLUE = "#1759AC"
GREEN = "#087F68"
ACCENT = "#BE4B25"
WORKERS = ["#1759AC", "#C25424", "#008467", "#8555A4"]
HEAD = "#102D46"
SIDES = ("before", "after")
LABELS = ("큐 대기 (건)", "완료 (편/초)", "워커 CPU (%)", "워커 RSS (MiB)",
          "단계 점유율 (%)", "DB 연결 (개)", "DB CPU (%)")


def style():
    family = next((f.name for f in fonts.fontManager.ttflist if "Noto Sans CJK" in f.name), "DejaVu Sans")
    plt.rcParams.update({"font.family": family, "font.size": 9, "axes.unicode_minus": False,
                         "text.color": HEAD, "ytick.color": HEAD, "xtick.color": HEAD,
                         "axes.spines.top": False, "axes.spines.right": False,
                         "axes.spines.left": False, "axes.spines.bottom": False})


def series(rows, key):
    return np.array([s.get(key, np.nan) for s in rows], dtype=float)


def draw(axes, rows, limit):
    x = np.arange(len(rows))
    for i, ax in enumerate(axes):
        ax.grid(axis="y", color="#DBE5ED", lw=.65)
        ax.tick_params(length=0, pad=4, labelleft=True)
        ax.yaxis.set_major_locator(MaxNLocator(3, integer=i in (0, 1, 5), min_n_ticks=2))
        if limit:
            ax.axvspan(0, STARTUP, color="#EEEFF3", lw=0)
            ax.axvspan(limit, max(len(rows), limit), color="#FCEBDF", lw=0)
            ax.axvline(limit, color=ACCENT, linestyle="--", linewidth=.9)
    axes[0].fill_between(x, 0, series(rows, "waiting"), color="#CCDFF4", step="post")
    axes[0].step(x, series(rows, "waiting"), color=BLUE, lw=1.15, where="post")
    axes[1].vlines(x, 0, series(rows, "completed"), color=GREEN, lw=1, alpha=.68)
    for j, color in enumerate(WORKERS, 1):
        axes[2].plot(x, series(rows, f"w{j}_cpu"), color=color, lw=.85, alpha=.82)
        axes[3].plot(x, series(rows, f"w{j}_rss")/MIB, color=color, lw=1)
    for stage, color in zip(("stt", "vision", "embed"), WORKERS[:3], strict=True):
        pct = 100*series(rows, stage+"_busy")/series(rows, stage+"_cap")
        axes[4].step(x, pct, where="post", color=color, lw=.95, alpha=.87)
    axes[5].plot(x, series(rows, "connections"), color=HEAD, lw=1.2)
    axes[6].plot(x, series(rows, "db_cpu"), color=BLUE, lw=1)
    axes[6].set_xlabel("첫 요청 이후 시간 (초)")


def legend(figure, labels, x, y):
    handles = [Line2D([0], [0], color=c, lw=2) for c in WORKERS[:len(labels)]]
    figure.legend(handles, labels, ncol=len(labels), loc="upper left", bbox_to_anchor=(x, y),
                  frameon=False, handlelength=1.35, columnspacing=1.25, handletextpad=.5, fontsize=8.5)


def plot(name, number, pair, rate, duration, title):
    style()
    limit = duration if rate else 0
    fig, axes = plt.subplots(len(LABELS), 2, sharex=True, sharey="row", figsize=(11.2, 9.15))
    fig.subplots_adjust(top=.86, bottom=.066, left=.154, right=.977, hspace=.33, wspace=.116)
    fig.text(.028, .964, f"{title}  ·  {number}회차", size=15, weight="bold")
    desc = f"회색은 최초 {STARTUP}초, 주황색은 유입 중단 후 배출 구간" if rate else "워밍업 제외  ·  단건 등록  ·  1초 간격"
    fig.text(.029, .931, desc, size=9.5, color="#435C71")
    legend(fig, ["워커 1", "워커 2", "워커 3", "워커 4"], .447, .982)
    legend(fig, ["STT", "Vision", "임베딩"], .447, .948)
    for col, label in enumerate(("변경 전   dda96d8", "변경 후   ed54a5c")):
        rows = pair[col]
        axes[0, col].set_title(label, fontsize=11, weight="bold", color=HEAD, pad=11)
        if rows:
            draw(axes[:, col], rows, limit)
        else:
            axes[0, col].text(.5, .4, "중단 조건에 따라 미실행", transform=axes[0, col].transAxes, ha="center")
    axes[0, 0].set_xlim(0, max(map(len, pair)))
    for i, label in enumerate(LABELS):
        ax = axes[i, 0]
        fig.text(.018, (ax.get_position().y0+ax.get_position().y1)/2, label, size=9, va="center")
        if i != 3:
            ax.set_ylim(bottom=0, top=max(1.1, ax.get_ylim()[1]))
    axes[4, 0].set_ylim(-5, 105)
    axes[4, 0].set_yticks([0, 50, 100])
    fig.savefig(BASE / f"{name}-{number}.png", dpi=124, facecolor="white")
    plt.close(fig)


def analyze(label, title):
    raw = {s: defaultdict(list) for s in SIDES}
    measures = {s: [] for s in SIDES}
    for n in range(1, 4):
        pair = []
        for side in SIDES:
            folder = BASE / f"{label}-{side}-{n}"
            if not (folder / "result.json").is_file():
                pair.append([])
                continue
            args = json.loads((folder / "config.json").read_text())["args"]
            metrics, values, timeline = metrics_for_run(folder)
            measures[side].append(metrics)
            pair.append(timeline)
            for key, items in values.items():
                raw[side][key].extend(items)
        if any(pair):
            plot(label, n, pair, args["rate"], args["duration"], title)
    tests = compare_distributions(raw)
    (BASE / f"{label}-tests.json").write_text(json.dumps(tests, indent=2))
    print(label, {s: [(v["done"], round(v["rps"], 4), round(v["latency"]["total"]["p50"], 2))
                      for v in measures[s]] for s in SIDES})


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("label")
    cli.add_argument("title")
    args = cli.parse_args()
    analyze(args.label, args.title)
