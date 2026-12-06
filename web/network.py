"""Network work and rate estimates from canonical block intervals."""
from vanite.sdk_mining import LOCAL_V3, PUBLIC_V3, V3_NETWORK


WINDOWS = (60, 360, 1440)
DEFAULT_WINDOW = 360
MAX_TARGET = (1 << 160) - 1
# Genesis storage :vanitypow:asert:v1 in the public-v3 and local-v3 chain specs.
INITIAL_TARGET = {
    PUBLIC_V3.chain_id: 0x0000000024A67FCD1FA7A39FC8E88B57B9C1622E,
    LOCAL_V3.chain_id: MAX_TARGET,
}[V3_NETWORK.chain_id]


def block_target(parent_height, parent_stamp, *, genesis_time=V3_NETWORK.genesis_time, initial=INITIAL_TARGET):
    """Match node/src/pow.rs, including Rust's truncation toward zero for signed division."""
    error = (parent_stamp - genesis_time - 60 * parent_height) * 65536
    exponent = abs(error) // 600
    shifts, fraction = divmod(-exponent if error < 0 else exponent, 65536)
    factor = 65536 + ((195766423245049 * fraction + 971821376 * fraction**2
                       + 5127 * fraction**3 + (1 << 47)) >> 48)
    value = initial * factor
    shift = shifts - 16
    if shift >= 160:
        return MAX_TARGET
    target = value << shift if shift >= 0 else value >> min(-shift, 255)
    return max(1, min(MAX_TARGET, target))


def difficulty(parent_height, parent_stamp):
    return (1 << 160) // (block_target(parent_height, parent_stamp) + 1)


def statistics(db, height, window):
    # Include the parent of the first observed block. Every unit of work then
    # has exactly one complete time interval, including after a tip replacement.
    blocks = db.execute("SELECT height,stamp FROM blocks WHERE height BETWEEN ? AND ? ORDER BY height",
                        (max(0, height - window), height)).fetchall()
    count = len(blocks) - 1
    first, tip = blocks[0], blocks[-1]
    elapsed = tip["stamp"] - first["stamp"]
    group_size = max(1, (count + 59) // 60)
    samples = []
    total = 0
    for offset in range(0, count, group_size):
        end = min(offset + group_size, count)
        start_block, end_block = blocks[offset], blocks[end]
        work = sum(difficulty(row["height"], row["stamp"]) for row in blocks[offset:end])
        seconds = end_block["stamp"] - start_block["stamp"]
        total += work
        samples.append({"from_height": start_block["height"] + 1, "to_height": end_block["height"],
                        "start_time": start_block["stamp"], "end_time": end_block["stamp"],
                        "work": str(work), "hashrate": work / seconds, "mean_difficulty": work / (end - offset)})
    return {"window": window, "block_count": count, "height": height, "start_time": first["stamp"],
            "end_time": tip["stamp"], "elapsed_seconds": elapsed, "work": str(total),
            "hashrate": total / elapsed if elapsed else None, "mean_difficulty": total / count if count else None,
            "next_difficulty": str(difficulty(height, tip["stamp"])), "blocks_per_sample": group_size, "samples": samples}
