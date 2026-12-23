"""Guard 决策层，仅在本地提取/重判时加载。输入不含字幕内容、旧声纹标签或场景标签。"""

from collections import Counter

import numpy as np

from .voiceprint import reduce_prototype_sims

EXCLUDED, UNLIKELY, LOCAL_ONLY, CONFIRMED = -1, 0, 1, 2


def normalize(x):
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-8)


def rank(scores):
    order = scores.argsort(axis=1)
    top = order[:, -1]
    val = scores[np.arange(len(top)), top]
    runner = scores[np.arange(len(top)), order[:, -2]] if scores.shape[1] > 1 else -1
    return top, val, val - runner


def presence(t, duration, static, owner, names, thresholds, override):
    """先验只看静态分。区间按起点左闭右开，后写规则可覆盖场次规则。"""
    block = (t // 300).astype(int)
    top, score, gap = rank(static)
    high = (duration >= 1.5) & (score >= .64) & (gap >= .07)
    state = np.zeros(static.shape, dtype=np.int8)
    for j in range(len(names)):
        votes = Counter(block[high & (top == j)])
        if j == owner or (sum(votes.values()) >= 15 and sum(n >= 2 for n in votes.values()) >= 4):
            state[:, j] = CONFIRMED
        else:
            state[:, j] = [LOCAL_ONLY if votes[b] >= 4 else UNLIKELY for b in block]

    long = duration >= 1.5
    pure = owner >= 0 and long.any() and (static[long, owner] >= thresholds[owner]).mean() >= .86
    solo = np.full(len(t), pure, dtype=bool)
    disable = np.zeros(len(t), dtype=bool)
    for rule in [override, *override.get("intervals", [])]:
        mask = (t >= rule.get("start_sec", 0)) & (t < rule.get("end_sec", np.inf))
        for key, value in (("confirmed_members", CONFIRMED), ("excluded_members", EXCLUDED)):
            for name in rule.get(key, []):
                if name in names:
                    state[mask, names.index(name)] = value
        if "disable_guest" in rule:
            disable[mask] = rule["disable_guest"]
        if "force_solo" in rule:
            solo[mask] = rule["force_solo"]
            if rule["force_solo"] and owner >= 0:
                state[mask] = np.minimum(state[mask], UNLIKELY)
                state[mask, owner] = CONFIRMED
    count = (state == CONFIRMED).sum(axis=1)
    solo &= (count == 1) & (owner >= 0) & (state[:, owner] == CONFIRMED)
    guest = (count == 1) & ~solo & ~disable
    return state, block, solo, count >= 2, guest


def mixed_windows(scores, wi, rms, p90, duration, state, thresholds):
    """至少两种连续两窗稳定的声源。停顿不算外部声源，平票不猜成员。"""
    if not len(wi):
        return {}
    top, val, gap = rank(scores)
    strong = (val >= thresholds[top] + .035) & (gap >= .04) & (state[wi, top] >= LOCAL_ONLY)
    external = (val < .36) & (rms >= np.maximum(.010, p90[wi] * .25))
    labels = np.where(strong, top, np.where(external, -1, -2))
    edges = np.r_[0, np.flatnonzero(np.diff(wi)) + 1, len(wi)]
    mixed = {}
    for a, b in zip(edges, edges[1:]):
        i = wi[a]
        if b - a < 4 or duration[i] < 3:
            continue
        seq = labels[a:b]
        stable = set(seq[:-1][seq[:-1] == seq[1:]]) - {-2}
        if len(stable) >= 2:
            counts = Counter(j for j in seq if j in stable and j >= 0 and state[i, j] == CONFIRMED)
            best = counts.most_common(2)
            mixed[i] = best[0][0] if best and (len(best) == 1 or best[0][1] > best[1][1]) else None
    return mixed


def adapt(x, static, t, blocks, state, valid):
    """同成员每分钟至多两个正锚点，目标块完全留出。"""
    top, score, gap = rank(static)
    fused = static.copy()
    counts = []
    for j in range(static.shape[1]):
        ids = np.flatnonzero(valid & (top == j) & (score >= .64) & (gap >= .07) & (state[:, j] == CONFIRMED))
        seen = Counter()
        anchors = []
        for i in ids[np.argsort(-score[ids], kind="stable")]:
            minute = int(t[i] // 60)
            if seen[minute] < 2:
                anchors.append(i)
                seen[minute] += 1
        counts.append(len(anchors))
        if len(anchors) < 10:
            continue
        ids = np.asarray(anchors)
        for k in np.unique(blocks):
            use = ids[blocks[ids] != k]
            if len(use) < 10 or len(set(blocks[use])) < 4:
                continue
            test = (blocks == k) & (state[:, j] == CONFIRMED)
            center = normalize(x[use].mean(0))
            fused[test, j] = .75 * static[test, j] + .25 * (x[test] @ center)
    return fused, counts


def average_link(x, threshold=.43):
    """小样本平均链接聚类。按簇大小更新余弦均值，移除已合并的行列。"""
    similarity = x @ x.T
    np.fill_diagonal(similarity, -np.inf)
    groups = {i: [i] for i in range(len(x))}
    while len(groups) > 1:
        i, j = divmod(int(similarity.argmax()), len(x))
        if similarity[i, j] < threshold:
            break
        a, b = len(groups[i]), len(groups[j])
        mean = (a * similarity[i] + b * similarity[j]) / (a + b)
        similarity[i] = similarity[:, i] = mean
        similarity[j] = similarity[:, j] = -np.inf
        groups[i].extend(groups.pop(j))
    return groups.values()


def guest_scores(x, static, prototypes, blocks, state, eligible, valid):
    scores = np.zeros(len(x), dtype=np.float32)
    clusters = Counter()
    if not eligible.any():
        return scores, clusters
    residual = eligible & valid & (static.max(1) < .56) & (np.linalg.norm(x, axis=1) > .9)
    residual &= np.where(state == CONFIRMED, static, -1).max(1) < .49
    idx = np.flatnonzero(residual)
    idx = idx[np.linspace(0, len(idx) - 1, min(len(idx), 500), dtype=int)]
    for group in average_link(x[idx]):
        ids = idx[group]
        center = normalize(x[ids].mean(0))
        if (len(ids) < 8 or len(set(blocks[ids])) < 3 or (prototypes @ center).max() >= .55
                or np.median(x[ids] @ center) <= .63):
            clusters["unresolved"] += 1
            continue
        clusters["guest_confirmed"] += 1
        for k in np.unique(blocks[eligible]):
            use = ids[blocks[ids] != k]
            if len(use) < 5 or len(set(blocks[use])) < 2:
                continue
            held_out = normalize(x[use].mean(0))
            if (prototypes @ held_out).max() < .55:
                test = eligible & (blocks == k)
                scores[test] = np.maximum(scores[test], x[test] @ held_out)
    return scores, clusters


def decide(features, t, end, up_name, names, prototypes, owners, thrs, override):
    x = normalize(features["X_fp16"].astype(np.float32))
    raw = x @ prototypes.T
    static = reduce_prototype_sims(raw, owners, len(names))
    thresholds = np.array([thrs.get("per_member", {}).get(m, {}).get("host_thr", thrs.get("host_thr", .5))
                           for m in names], dtype=np.float32)
    owner = names.index(up_name) if up_name in names else -1
    duration = end - t
    state, blocks, solo, group, eligible = presence(t, duration, static, owner, names, thresholds, override)
    windows = normalize(features["W_fp16"].astype(np.float32))
    ws = reduce_prototype_sims(windows @ prototypes.T, owners, len(names))
    mixed = mixed_windows(ws, features["wi"], features["rms"], features["p90"], duration, state, thresholds)
    valid = (duration >= 1.6) & (duration <= 8.5)
    valid[list(mixed)] = False
    fused, anchors = adapt(x, static, t, blocks, state, valid)
    guest, clusters = guest_scores(x, static, prototypes, blocks, state, eligible, valid)
    top, score, gap = rank(fused)
    prior = state[np.arange(len(t)), top]
    owners_arr = np.asarray(owners)
    proto_counts = np.bincount(owners_arr, minlength=len(names))
    best_two = owners_arr[raw.argsort(axis=1)[:, -2:]]
    agree = (proto_counts[top] < 2) | ((best_two == top[:, None]).all(1) & (best_two.shape[1] == 2))
    floor = np.where(prior == CONFIRMED, thresholds[top], np.where(prior == LOCAL_ONLY, .63, .73))
    floor = np.where(solo, np.where(top == owner, floor - .035, np.maximum(.73, floor)), floor)
    margin = np.where(prior == CONFIRMED, np.where(solo, .01, np.where(group, .012, .025)),
                      np.where(prior == LOCAL_ONLY, .065, .10))
    ambiguous = (gap < margin) | ((prior < CONFIRMED) & ~agree)
    veto = (guest >= .58) & (guest > score + .06) & (score < .64)
    accepted = (prior != EXCLUDED) & ~ambiguous & (score >= floor) & ~veto
    audio = np.any(x, axis=1)
    p90 = np.asarray(features["p90"], dtype=np.float32)
    base_accepted = accepted.copy()
    strong = solo & base_accepted & (top == owner) & (score >= .61)
    smooth = solo & audio & ~base_accepted & (duration < 1.4) & (top == owner) & (gap >= .025) & (score >= floor - .045)
    for i in np.flatnonzero(smooth):
        if (0 < i < len(t) - 1 and strong[i-1] and strong[i+1]
                and 0 <= t[i] - end[i-1] <= .6 and 0 <= t[i+1] - end[i] <= .6):
            accepted[i] = True

    # 方案 F：仅在 Guard 声学纯单播的干净主播语段中，针对 <=0.6s 极短句放宽双侧强锚点平滑窗（<=1.5s）
    short_smoothed = 0
    short_cand = (
        solo & audio & ~accepted & ~veto & (prior != EXCLUDED)
        & (duration <= .6) & (top == owner) & (score >= .38) & (gap >= .025) & (p90 >= .01)
    )
    if short_cand.any():
        owner_long = base_accepted & (top == owner) & (duration >= 1.0)
        competing = (base_accepted & (top != owner)) | (~base_accepted & audio & (duration >= 1.5))
        if mixed:
            for mi in mixed:
                if not solo[mi]:
                    competing[mi] = True
        for i in np.flatnonzero(short_cand):
            if not (0 < i < len(t) - 1 and strong[i-1] and strong[i+1]):
                continue
            if not (0 <= t[i] - end[i-1] <= 1.5 and 0 <= t[i+1] - end[i] <= 1.5):
                continue
            lo = max(0, i - 5)
            hi = min(len(t), i + 6)
            nb_owner = int(owner_long[lo:hi].sum()) - int(owner_long[i])
            nb_comp = int(competing[lo:hi].sum()) - int(competing[i])
            if nb_owner >= 4 and nb_comp == 0:
                accepted[i] = True
                short_smoothed += 1

    results = []
    for i, j in enumerate(top):
        name = ""
        sim = float(static[i].max())
        if not audio[i]:
            label, sim = "unknown", None
        elif prior[i] == EXCLUDED:
            label = "external"
        elif i in mixed and not solo[i]:
            label = "mixed"
            dominant = mixed[i]
            if dominant is not None:
                name, sim = names[dominant], float(static[i, dominant])
        elif accepted[i]:
            label, name, sim = "host", names[j], float(static[i, j])
        else:
            uncertain = (score[i] >= floor[i] and ambiguous[i]) or (prior[i] == LOCAL_ONLY and not agree[i])
            label = "unknown" if uncertain and not veto[i] else "external"
        results.append((label, round(sim, 4) if sim is not None else None, name))
    summary = {
        "version": 2, "strategy": "Guard", "anchors": dict(zip(names, anchors)),
        "confirmed": [m for j, m in enumerate(names) if (state[:, j] == CONFIRMED).any()],
        "solo_lines": int(solo.sum()), "group_lines": int(group.sum()), "guest_enabled": bool(eligible.any()),
        "clusters": dict(clusters), "guest_veto": int((veto & ~ambiguous & (score >= floor)).sum()),
        "short_smoothed": int(short_smoothed),
    }
    return results, summary
