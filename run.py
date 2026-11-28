#!/usr/bin/env python3
"""贴吧自动签到入口（手机端内核 + 自建五层防漏签骨架）

内核：LuoSue/TiebaSignIn-1 的 tieba_client.py（单 BDUSS / 手机端接口 / 失败二轮重试）
骨架：沿用 edawebs 自建项目的状态文件契约、--backup 幂等、北京时间约定。

状态文件 cache/signin-status.json 字段与旧项目完全一致，供 cross_check.py 跨仓库巡检读取：
    date / time / workflow / total / success / signed / fail / [error]

用法：
    python run.py                # 主签/补签/看门狗：正常签到
    python run.py --backup       # 兜底/巡检：今日已全签则静默跳过
"""
import json
import logging
import os
import sys
import time
import random
from datetime import datetime, timedelta, timezone

from tieba_client import TiebaClient

# GitHub Actions runner 为 UTC，统一用北京时间写入与判断"今天"（铁律：写入与判断共用同一函数）
CST = timezone(timedelta(hours=8))
logging.Formatter.converter = staticmethod(
    lambda s: datetime.fromtimestamp(s, CST).timetuple()
)
logging.basicConfig(
    level=logging.INFO,
    format="[%(levelname)s] %(asctime)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

STATUS_PATH = "cache/signin-status.json"


def now_cst():
    """当前北京时间。写入状态与判断今日是否已签必须共用此函数。"""
    return datetime.now(CST)


def write_status(counts, workflow, error=None):
    """写入签到状态，字段契约与旧项目一致，cross_check.py 可直接读取。"""
    os.makedirs("cache", exist_ok=True)
    now = now_cst()
    status = {
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "workflow": workflow,
        "total": sum(counts.values()) if error is None else 0,
        "success": counts.get("success", 0) if error is None else 0,
        "signed": counts.get("signed", 0) if error is None else 0,
        "fail": counts.get("fail", 0) if error is None else -1,
    }
    if error:
        status["error"] = str(error)[:200]
    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)
    return status


def already_signed_today():
    """今日已全签且无失败 -> True。兜底/巡检模式据此短路，避免无意义复查。"""
    try:
        with open(STATUS_PATH, "r", encoding="utf-8") as f:
            status = json.load(f)
    except Exception:
        return False
    if status.get("date") != now_cst().strftime("%Y-%m-%d"):
        return False
    if status.get("error"):
        return False
    return status.get("total", 0) > 0 and status.get("fail", 0) == 0


def sign_round(client, forums, tbs, counts, *, delay_range, extra_rest, prefix=""):
    """对 forums 执行一轮签到，返回仍然失败的贴吧列表。"""
    failed = []
    total = len(forums)
    for idx, forum in enumerate(forums):
        time.sleep(random.uniform(*delay_range))
        if (idx + 1) % 10 == 0:
            extra = random.uniform(*extra_rest)
            logger.info(f"已处理 {idx + 1}/{total} 个，休息 {extra:.1f}s ...")
            time.sleep(extra)

        fid, fname = forum.get("id", ""), forum.get("name", "")
        result = client.sign_forum(fid, fname, tbs)
        st = result["status"]
        tag = f"【{fname}】({prefix}{idx + 1}/{total})"
        if st == "success":
            counts["success"] += 1  # 今日新签成功
            rank = f"，第 {result['rank']} 个签到" if result.get("rank") else ""
            logger.info(f"{tag} 签到成功{rank}")
        elif st == "exist":
            counts["signed"] += 1  # 今日已签（幂等）
            logger.info(f"{tag} {result['message']}")
        elif st == "shield":
            counts["signed"] += 1  # 被屏蔽视为已处理，不计失败
            logger.warning(f"{tag} {result['message']}")
        else:
            counts["fail"] += 1
            logger.error(f"{tag} 签到失败: {result['message']}")
            failed.append(forum)
    return failed


def run(workflow, backup_mode):
    bduss = os.environ.get("BDUSS", "").strip()
    if not bduss:
        raise RuntimeError("未找到 BDUSS Secret，请在仓库 Settings > Secrets 重填")

    if backup_mode and already_signed_today():
        logger.info("兜底/巡检：今日已全部签到，跳过复查")
        print("NOOP: 今日已全签")
        return 0

    client = TiebaClient(bduss)

    logger.info("正在获取 tbs...")
    tbs = client.get_tbs()
    if not tbs:
        raise RuntimeError("获取 tbs 失败（BDUSS 可能失效）")

    logger.info("正在获取关注的贴吧列表...")
    forums = client.get_favorites()
    if not forums:
        raise RuntimeError("未获取到关注的贴吧（BDUSS 可能失效）")

    total = len(forums)
    counts = {"success": 0, "signed": 0, "fail": 0}

    logger.info(f"第 1 轮签到，共 {total} 个贴吧")
    failed = sign_round(client, forums, tbs, counts,
                        delay_range=(1.0, 2.5), extra_rest=(5, 10))

    if failed:
        logger.info(f"===== 第 1 轮结束，{len(failed)} 个失败，15 秒后重试 =====")
        time.sleep(15)
        new_tbs = client.get_tbs()
        if new_tbs:
            tbs = new_tbs
            logger.info("已刷新 tbs")
        # 重试成功会再次计数，先把首轮的失败扣回，避免重复计
        counts["fail"] -= len(failed)
        failed = sign_round(client, failed, tbs, counts,
                            delay_range=(1.5, 3.0), extra_rest=(5, 8),
                            prefix="重试 ")

    status = write_status(counts, workflow)
    logger.info("签到状态: " + json.dumps(status, ensure_ascii=False))
    print("RESULT: " + json.dumps(status, ensure_ascii=False))

    # 兜底/巡检模式：今日已全签(全部 exist/signed)时不算失败；只有真正 fail 才标红
    if counts["fail"] > 0:
        logger.warning(f"{counts['fail']} 个贴吧签到失败")
        return 1
    return 0


if __name__ == "__main__":
    workflow = os.getenv("WORKFLOW_NAME", "sign-in")
    backup_mode = ("--backup" in sys.argv) or (os.getenv("BACKUP_MODE") == "1")
    logger.info(f"===== 工作流: {workflow} {'(兜底/巡检模式)' if backup_mode else ''} =====")
    try:
        code = run(workflow, backup_mode)
    except Exception as e:
        logger.error(f"签到流程异常: {e}")
        write_status({"success": 0, "signed": 0, "fail": -1}, workflow, error=e)
        print("ERROR: " + str(e)[:200])
        code = 1
    sys.exit(code)
