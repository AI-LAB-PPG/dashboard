from typing import Dict, Any, List, Optional, Sequence

import numpy as np
import heartpy as hp
import logging
import os


access_log = logging.getLogger("django.request")

access_log.error(
    f"[WEAR_PROBE] wear_runtime LOADED "
    f"file={__file__} pid={os.getpid()}"
)


# =====================================================
# PPG 기존 설정
# =====================================================

SAMPLE_RATE = 25

TYPICAL_STD = 4000

THRESHOLD_LOW = TYPICAL_STD * 0.2
THRESHOLD_HIGH = TYPICAL_STD * 25

SUBCHUNK_COUNT = 5


# =====================================================
# IMU 설정
# =====================================================

STANDARD_GRAVITY = 9.80665

MOTION_WINDOW_MS = 1000
MOTION_MIN_SAMPLES = 3

MOTION_DEV_THR = 0.04
MOTION_STD_THR = 0.025
MOTION_MAD_THR = 0.02

IMU_SAMPLE_RATE = 25

# 실제 DB 샘플은 m/s² 형태로 추정됨
IMU_UNIT = "auto"

MOTION_RATIO_THR = 0.3
MOTION_MIN_WINDOWS = 6


# =====================================================
# 기존 PPG 전처리
# =====================================================

def _preprocess_green(
    values: list | np.ndarray,
    sr: int,
) -> np.ndarray:

    x = np.asarray(
        values,
        dtype=float,
    ).ravel()

    if x.size == 0:
        return x

    finite = np.isfinite(x)

    if not finite.any():
        return np.array([], dtype=float)

    med = np.median(x[finite])

    x[~finite] = med

    mad = np.median(
        np.abs(x - med)
    ) or 1e-9

    lo = med - 8.0 * mad
    hi = med + 8.0 * mad

    x = np.clip(x, lo, hi)

    x = x - np.median(x)

    return x


# =====================================================
# IMU: 가속도 크기 계산
# =====================================================

def _to_svm(
    imu: Sequence,
    unit: str = IMU_UNIT,
) -> np.ndarray:

    a = np.asarray(
        imu,
        dtype=float,
    )

    # [ax, ay, az] → SVM
    if a.ndim == 2 and a.shape[1] >= 3:
        a = np.sqrt(
            a[:, 0] ** 2
            + a[:, 1] ** 2
            + a[:, 2] ** 2
        )

    a = a.ravel()

    if a.size:
        a = a[np.isfinite(a)]

    if a.size and (
        unit == "g"
        or (
            unit == "auto"
            and np.median(a) < 3.0
        )
    ):
        a = a * STANDARD_GRAVITY

    return a


# =====================================================
# IMU: 1초 구간 움직임 판정
# =====================================================

def _motion_label(
    svm_window: np.ndarray,
) -> str:

    n = svm_window.size

    if n < MOTION_MIN_SAMPLES:
        return "no_imu"

    gn = svm_window / STANDARD_GRAVITY

    mean = float(gn.mean())

    dev_from_1g = abs(mean - 1.0)

    std = float(
        np.sqrt(
            np.mean((gn - mean) ** 2)
        )
    )

    s = np.sort(gn)

    med = float(s[n // 2])

    mad = float(
        np.sort(
            np.abs(s - med)
        )[n // 2]
    ) * 1.4826

    stable = (
        dev_from_1g < MOTION_DEV_THR
        and std < MOTION_STD_THR
        and mad < MOTION_MAD_THR
    )

    return "stable" if stable else "motion"


# =====================================================
# IMU: 1초 창 분할
# =====================================================

def _split_windows(
    svm: np.ndarray,
    ts_ms: Optional[Sequence],
    imu_sr: int,
) -> List[np.ndarray]:

    if ts_ms is not None:

        t = np.asarray(
            ts_ms,
            dtype=float,
        ).ravel()

        if t.size != svm.size:
            raise ValueError(
                f"imu_ts_ms length {t.size} "
                f"!= imu length {svm.size}"
            )

        if t.size == 0:
            return []

        idx = (
            (t - t.min()) // MOTION_WINDOW_MS
        ).astype(int)

        return [
            svm[idx == k]
            for k in range(int(idx.max()) + 1)
        ]

    step = max(
        int(
            imu_sr * MOTION_WINDOW_MS / 1000
        ),
        1,
    )

    return [
        svm[i:i + step]
        for i in range(0, svm.size, step)
    ]


# =====================================================
# IMU: 청크 단위 움직임 판정
# =====================================================

def analyze_motion(
    imu: Optional[Sequence],
    imu_ts_ms: Optional[Sequence] = None,
    imu_sr: int = IMU_SAMPLE_RATE,
) -> Dict[str, Any]:

    if imu is None:
        return {
            "checked": False,
            "reason": "no_imu_input",
        }

    svm = _to_svm(imu)

    if svm.size == 0:
        return {
            "checked": False,
            "reason": "empty_imu",
        }

    labels = [
        _motion_label(w)
        for w in _split_windows(
            svm,
            imu_ts_ms,
            imu_sr,
        )
    ]

    n_motion = labels.count("motion")
    n_stable = labels.count("stable")

    n_labeled = n_motion + n_stable

    if n_labeled < MOTION_MIN_WINDOWS:
        return {
            "checked": False,
            "reason": "too_few_imu_windows",
            "n_motion": n_motion,
            "n_stable": n_stable,
            "n_no_imu": labels.count("no_imu"),
        }

    ratio = n_motion / n_labeled

    return {
        "checked": True,
        "is_motion": ratio >= MOTION_RATIO_THR,
        "motion_ratio": ratio,
        "n_motion": n_motion,
        "n_stable": n_stable,
        "n_no_imu": labels.count("no_imu"),
    }


# =====================================================
# PPG + IMU 착용 감지
# =====================================================

def analyze_ppg_chunk(
    ppg_values: List[float],
    imu: Optional[Sequence] = None,
    imu_ts_ms: Optional[Sequence] = None,
    imu_sr: int = IMU_SAMPLE_RATE,
) -> Dict[str, Any]:

    access_log.error(
        "[WEAR_PROBE] analyze_ppg_chunk ENTER"
    )

    try:
        # 기존 PPG 전처리
        data_raw = _preprocess_green(
            ppg_values,
            SAMPLE_RATE,
        )

        if data_raw.size == 0:
            return {
                "result": "invalid",
                "reason": "empty_or_all_nonnumeric",
            }

        # 새로 추가된 IMU 분석
        motion = analyze_motion(
            imu,
            imu_ts_ms,
            imu_sr,
        )

        access_log.info(
            f"[WEAR_DBG] motion={motion}"
        )

        # 기존 PPG 필터링 유지
        filtered = hp.filter_signal(
            data_raw,
            [0.5, 8],
            sample_rate=SAMPLE_RATE,
            order=3,
            filtertype="bandpass",
        )

        # amp/std 판정은 THRESHOLD_LOW/HIGH가 캘리브레이션된 스케일과 맞도록
        # 대역통과 필터 이전(data_raw) 신호 기준으로 계산한다.
        amp = float(np.ptp(data_raw))
        std = float(np.std(data_raw))

        access_log.info(
            f"[WEAR_DBG] len={len(filtered)} "
            f"amp={amp:.2f} std={std:.2f}"
        )

        # 기존 HeartPy 처리 유지
        try:
            wd, m = hp.process(
                filtered,
                sample_rate=SAMPLE_RATE,
            )

            bpm = float(m.get("bpm", 0.0))

            peaks = len(
                wd.get("peaklist", [])
            )

            removed = len(
                wd.get("removed_beats", [])
            )

            access_log.info(
                f"[WEAR_DBG] bpm={bpm:.1f} "
                f"peaks={peaks} removed={removed}"
            )

        except Exception as e:
            access_log.info(
                f"[WEAR_DBG] HeartPy 처리 실패: "
                f"{type(e).__name__} - {e}"
            )

            return {
                "result": "error",
                "detail": str(e),
            }

        # 기존 PPG 생리적 유효성 판단
        is_valid = (
            30 < bpm < 200
            and (peaks - removed)
            > (len(filtered) / SAMPLE_RATE) / 2
        )

        if not is_valid:

            if (
                amp < THRESHOLD_LOW
                or amp > THRESHOLD_HIGH
            ):
                return {
                    "result": "non_wear",
                    "reason": "fallback_amp_check",
                }

            return {
                "result": "invalid",
                "reason": "physio",
                "motion": motion,
            }

        # ==========================================
        # 새로 추가된 IMU 움직임 검사
        # ==========================================

        if (
            motion.get("checked")
            and motion.get("is_motion")
        ):
            access_log.info(
                "[WEAR_DBG] invalid: motion "
                f"ratio={motion['motion_ratio']:.2f}"
            )

            return {
                "result": "invalid",
                "reason": "motion",
                "motion": motion,
            }

        # ==========================================
        # 기존 PPG 5개 구간 투표 유지
        # ==========================================

        chunk_len = len(data_raw)

        subchunk_len = (
            chunk_len // SUBCHUNK_COUNT
        )

        votes = []

        for i in range(SUBCHUNK_COUNT):

            sub = data_raw[
                i * subchunk_len:
                (i + 1) * subchunk_len
            ]

            amp_sub = np.ptp(sub)
            std_sub = np.std(sub)

            state = (
                "wear"
                if (
                    THRESHOLD_LOW
                    <= amp_sub
                    <= THRESHOLD_HIGH
                )
                else "non_wear"
            )

            votes.append(state)

            access_log.info(
                f"[WEAR_DBG] sub{i+1}: "
                f"amp={amp_sub:.1f} "
                f"std={std_sub:.1f} "
                f"state={state}"
            )

        wear_cnt = votes.count("wear")
        non_cnt = votes.count("non_wear")

        final = (
            "wear"
            if wear_cnt >= non_cnt
            else "non_wear"
        )

        access_log.info(
            f"[WEAR_DBG] final={final} "
            f"({wear_cnt}:{non_cnt})"
        )

        return {
            "result": final,
        }

    except Exception as e:

        access_log.exception(
            f"[WEAR_DBG] exception: "
            f"{type(e).__name__}: {e}"
        )

        return {
            "result": "error",
            "detail": str(e),
        }


# =====================================================
# 기존 출력 형식 유지
# =====================================================

def wear_green_to_pred(
    ppg_green: List[float],
    imu: Optional[Sequence] = None,
    imu_ts_ms: Optional[Sequence] = None,
    imu_sr: int = IMU_SAMPLE_RATE,
) -> Dict[str, Any]:

    print(
        "[WEAR_PROBE] >>> wear_green_to_pred CALLED "
        f"len={len(ppg_green) if ppg_green else 0}"
    )

    try:
        r = analyze_ppg_chunk(
            ppg_green or [],
            imu=imu,
            imu_ts_ms=imu_ts_ms,
            imu_sr=imu_sr,
        )

        res = r.get("result", "error")

        if res == "wear":
            return {
                "prob": None,
                "label": 1,
                "thr": None,
                "valid": True,
                "error": None,
            }

        if res == "non_wear":
            return {
                "prob": None,
                "label": 0,
                "thr": None,
                "valid": True,
                "error": None,
            }

        if res == "invalid":
            return {
                "prob": None,
                "label": None,
                "thr": None,
                "valid": False,
                "error": "invalid",
            }

        return {
            "prob": None,
            "label": None,
            "thr": None,
            "valid": False,
            "error": r.get("detail") or "error",
        }

    except Exception as e:
        return {
            "prob": None,
            "label": None,
            "thr": None,
            "valid": False,
            "error": f"wear_detect_failed: {e}",
        }