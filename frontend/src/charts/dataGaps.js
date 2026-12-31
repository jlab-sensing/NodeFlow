function isPlottableY(value) {
  if (typeof value === 'number') return Number.isFinite(value)
  if (typeof value === 'string' && value.trim() !== '') {
    return Number.isFinite(Number(value))
  }
  return false
}

export function hasPlottablePoint(points) {
  if (!Array.isArray(points)) return false
  return points.some((point) => isPlottableY(point?.y))
}

export function insertDataGaps(points, { multiplier = 3 } = {}) {
  if (!Array.isArray(points) || points.length === 0) return []

  const finitePoints = points.filter((point) => Number.isFinite(point?.x))
  let isSorted = true
  for (let i = 1; i < finitePoints.length; i += 1) {
    if (finitePoints[i].x < finitePoints[i - 1].x) {
      isSorted = false
      break
    }
  }

  const ordered = isSorted
    ? finitePoints
    : [...finitePoints].sort((a, b) => a.x - b.x)

  const deltas = []
  for (let i = 1; i < ordered.length; i += 1) {
    const dt = ordered[i].x - ordered[i - 1].x
    if (dt > 0) deltas.push(dt)
  }

  if (deltas.length < 2) return ordered

  deltas.sort((a, b) => a - b)
  const medianDt = deltas[Math.floor((deltas.length - 1) / 2)]
  const threshold = medianDt * multiplier

  const result = [ordered[0]]
  for (let i = 1; i < ordered.length; i += 1) {
    const prev = ordered[i - 1]
    const next = ordered[i]
    if (
      next.x - prev.x > threshold &&
      isPlottableY(prev.y) &&
      isPlottableY(next.y)
    ) {
      result.push({ x: prev.x + (next.x - prev.x) / 2, y: null })
    }
    result.push(next)
  }

  return result
}
