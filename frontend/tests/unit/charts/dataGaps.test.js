import { describe, expect, it } from 'vitest'
import { hasPlottablePoint, insertDataGaps } from '../../../src/charts/dataGaps'

const MINUTE = 60 * 1000
const HOUR = 60 * MINUTE

describe('insertDataGaps', () => {
  it('leaves regular intervals unchanged without inserting null points', () => {
    const points = [
      { x: 0, y: 1 },
      { x: 10 * MINUTE, y: 2 },
      { x: 20 * MINUTE, y: 3 },
      { x: 30 * MINUTE, y: 4 },
    ]

    expect(insertDataGaps(points)).toEqual(points)
  })

  it('inserts a single null point strictly between neighbors for an interior gap', () => {
    const points = [
      { x: 0, y: 1 },
      { x: 10 * MINUTE, y: 2 },
      { x: 20 * MINUTE, y: 3 },
      { x: 2 * HOUR, y: 4 },
      { x: 2 * HOUR + 10 * MINUTE, y: 5 },
    ]

    expect(insertDataGaps(points)).toEqual([
      { x: 0, y: 1 },
      { x: 10 * MINUTE, y: 2 },
      { x: 20 * MINUTE, y: 3 },
      { x: 20 * MINUTE + (2 * HOUR - 20 * MINUTE) / 2, y: null },
      { x: 2 * HOUR, y: 4 },
      { x: 2 * HOUR + 10 * MINUTE, y: 5 },
    ])
  })

  it('catches a large gap in a 3-point series using the lower median', () => {
    const points = [
      { x: 0, y: 10 },
      { x: 10 * MINUTE, y: 11 },
      { x: 5 * HOUR, y: 12 },
    ]

    expect(insertDataGaps(points)).toEqual([
      { x: 0, y: 10 },
      { x: 10 * MINUTE, y: 11 },
      { x: 10 * MINUTE + (5 * HOUR - 10 * MINUTE) / 2, y: null },
      { x: 5 * HOUR, y: 12 },
    ])
  })

  it('inserts breaks for multiple gaps and ignores minor timestamp jitter', () => {
    const points = [
      { x: 0, y: 1 },
      { x: 9 * MINUTE, y: 2 },
      { x: 21 * MINUTE, y: 3 },
      { x: 30 * MINUTE, y: 4 },
      { x: 90 * MINUTE, y: 5 },
      { x: 101 * MINUTE, y: 6 },
      { x: 110 * MINUTE, y: 7 },
      { x: 200 * MINUTE, y: 8 },
    ]

    expect(insertDataGaps(points)).toEqual([
      { x: 0, y: 1 },
      { x: 9 * MINUTE, y: 2 },
      { x: 21 * MINUTE, y: 3 },
      { x: 30 * MINUTE, y: 4 },
      { x: 60 * MINUTE, y: null },
      { x: 90 * MINUTE, y: 5 },
      { x: 101 * MINUTE, y: 6 },
      { x: 110 * MINUTE, y: 7 },
      { x: 155 * MINUTE, y: null },
      { x: 200 * MINUTE, y: 8 },
    ])
  })

  it('sorts unsorted timestamps without mutating input and preserves tie order', () => {
    const points = [
      { x: 20 * MINUTE, y: 4 },
      { x: 10 * MINUTE, y: 2 },
      { x: 0, y: 1 },
      { x: 10 * MINUTE, y: 3 },
      { x: 2 * HOUR, y: 5 },
    ]
    const original = [...points]

    const result = insertDataGaps(points)

    expect(points).toEqual(original)
    expect(result).toEqual([
      { x: 0, y: 1 },
      { x: 10 * MINUTE, y: 2 },
      { x: 10 * MINUTE, y: 3 },
      { x: 20 * MINUTE, y: 4 },
      { x: 20 * MINUTE + (2 * HOUR - 20 * MINUTE) / 2, y: null },
      { x: 2 * HOUR, y: 5 },
    ])
  })

  it('preserves pre-existing null and non-finite y values without adding redundant breaks', () => {
    const points = [
      { x: 0, y: 1 },
      { x: 10 * MINUTE, y: null },
      { x: 2 * HOUR, y: 2 },
      { x: 2 * HOUR + 10 * MINUTE, y: 3 },
      { x: 4 * HOUR, y: undefined },
      { x: 4 * HOUR + 10 * MINUTE, y: NaN },
      { x: 6 * HOUR, y: 4 },
    ]

    expect(insertDataGaps(points)).toEqual(points)
  })

  it('skips only points with non-finite x values', () => {
    const points = [
      { x: NaN, y: 1 },
      { x: 0, y: 2 },
      { x: Infinity, y: 3 },
      { x: 10 * MINUTE, y: 4 },
      { x: null, y: 5 },
      { x: 20 * MINUTE, y: 6 },
    ]

    expect(insertDataGaps(points)).toEqual([
      { x: 0, y: 2 },
      { x: 10 * MINUTE, y: 4 },
      { x: 20 * MINUTE, y: 6 },
    ])
  })

  it('returns short series (0, 1, 2 points) unchanged when ordered', () => {
    expect(insertDataGaps([])).toEqual([])
    expect(insertDataGaps([{ x: 0, y: 1 }])).toEqual([{ x: 0, y: 1 }])
    expect(
      insertDataGaps([
        { x: 0, y: 1 },
        { x: 5 * HOUR, y: 2 },
      ]),
    ).toEqual([
      { x: 0, y: 1 },
      { x: 5 * HOUR, y: 2 },
    ])
  })
})

describe('hasPlottablePoint', () => {
  it('returns false for empty, non-array, all-null, and non-finite series', () => {
    expect(hasPlottablePoint(null)).toBe(false)
    expect(hasPlottablePoint([])).toBe(false)
    expect(
      hasPlottablePoint([
        { x: 0, y: null },
        { x: 1, y: undefined },
        { x: 2, y: NaN },
        { x: 3, y: Infinity },
        { x: 4, y: '' },
        { x: 5, y: '   ' },
      ]),
    ).toBe(false)
  })

  it('returns true when at least one finite numeric value exists', () => {
    expect(
      hasPlottablePoint([
        { x: 0, y: null },
        { x: 1, y: 0 },
      ]),
    ).toBe(true)
    expect(hasPlottablePoint([{ x: 0, y: '12.5' }])).toBe(true)
    expect(hasPlottablePoint([{ x: 0, y: -3.2 }])).toBe(true)
  })
})
