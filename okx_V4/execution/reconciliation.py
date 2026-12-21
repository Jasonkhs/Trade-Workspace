"""Compare local and exchange snapshots; caller supplies normalized snapshots."""
def compare_positions(local_positions, exchange_positions, tolerance=1e-10):
    mismatches = []
    keys = set(local_positions) | set(exchange_positions)
    for instrument in sorted(keys):
        local = float(local_positions.get(instrument, 0.0))
        remote = float(exchange_positions.get(instrument, 0.0))
        if abs(local - remote) > tolerance:
            mismatches.append({"instrument": instrument, "local": local, "exchange": remote})
    return mismatches
