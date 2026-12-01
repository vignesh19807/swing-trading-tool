/**
 * @file StockDetail.history.test.js
 * @description Regression test suite for DEF-10: historical price data normalization
 * and loading-state completion in StockDetail -> PriceChart.
 */

import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'vite';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const frontendRoot = path.resolve(__dirname, '../..');

let passed = 0;
let total = 0;

function assert(condition, message) {
  total++;
  if (!condition) {
    console.error(`❌ FAILED: ${message}`);
    throw new Error(`Assertion failed: ${message}`);
  }
  passed++;
  console.log(`✅ PASS: ${message}`);
}

const sampleCandles = [
  { date: '2026-10-08', open: 3480.0, high: 3510.0, low: 3470.0, close: 3495.0, volume: 1250000 },
  { date: '2026-10-09', open: 3495.0, high: 3525.0, low: 3485.0, close: 3505.0, volume: 1420000 },
  { date: '2026-10-10', open: 3510.0, high: 3530.0, low: 3490.0, close: 3500.0, volume: 980000 },
];

async function runTests() {
  console.log('\n--- Running DEF-10 StockDetail History Regression Tests ---');

  const vite = await createServer({
    root: frontendRoot,
    server: { middlewareMode: true },
    appType: 'custom',
    logLevel: 'silent',
  });

  try {
    const { resolveHistoryState } = await vite.ssrLoadModule('/src/pages/StockDetail.jsx');
    const { default: PriceChart } = await vite.ssrLoadModule('/src/charts/PriceChart.jsx');

    // 1. Live API object payload { symbol, count, candles }
    const objectPayloadResult = resolveHistoryState({
      status: 'fulfilled',
      value: {
        symbol: 'TCS',
        count: sampleCandles.length,
        candles: sampleCandles,
      },
    });
    assert(objectPayloadResult.loading === false, 'Live object payload clears loading state');
    assert(objectPayloadResult.error === null, 'Live object payload produces null error');
    assert(
      Array.isArray(objectPayloadResult.data) && objectPayloadResult.data.length === 3,
      'Live object payload extracts candles array'
    );
    assert(
      objectPayloadResult.data[0].close === 3495.0,
      'Live object payload preserves candle OHLCV structure'
    );

    const chartFromObjectHtml = renderToStaticMarkup(
      React.createElement(PriceChart, {
        symbol: 'TCS',
        data: objectPayloadResult.data,
        loading: objectPayloadResult.loading,
        error: objectPayloadResult.error,
      })
    );
    assert(
      !chartFromObjectHtml.includes('Loading historical price chart data...'),
      'PriceChart does not stay in loading state for live object payload'
    );
    assert(
      chartFromObjectHtml.includes('<svg'),
      'PriceChart renders SVG chart for valid candles from live object payload'
    );

    // 2. Bare-array payload (mock mode / legacy contract)
    const arrayPayloadResult = resolveHistoryState({
      status: 'fulfilled',
      value: sampleCandles,
    });
    assert(arrayPayloadResult.loading === false, 'Bare-array payload clears loading state');
    assert(arrayPayloadResult.error === null, 'Bare-array payload produces null error');
    assert(
      Array.isArray(arrayPayloadResult.data) && arrayPayloadResult.data.length === 3,
      'Bare-array payload passes candle array through'
    );

    const chartFromArrayHtml = renderToStaticMarkup(
      React.createElement(PriceChart, {
        symbol: 'TCS',
        data: arrayPayloadResult.data,
        loading: arrayPayloadResult.loading,
        error: arrayPayloadResult.error,
      })
    );
    assert(
      chartFromArrayHtml.includes('<svg'),
      'PriceChart renders SVG chart for valid bare-array payload'
    );

    // 3. Empty candles array in object payload & empty bare array
    const emptyCandlesObjResult = resolveHistoryState({
      status: 'fulfilled',
      value: { symbol: 'TCS', count: 0, candles: [] },
    });
    assert(emptyCandlesObjResult.loading === false, 'Empty candles object clears loading state');
    assert(emptyCandlesObjResult.error === null, 'Empty candles object produces null error');
    assert(
      Array.isArray(emptyCandlesObjResult.data) && emptyCandlesObjResult.data.length === 0,
      'Empty candles object yields empty data array'
    );

    const emptyChartHtml = renderToStaticMarkup(
      React.createElement(PriceChart, {
        symbol: 'TCS',
        data: emptyCandlesObjResult.data,
        loading: emptyCandlesObjResult.loading,
        error: emptyCandlesObjResult.error,
      })
    );
    assert(
      emptyChartHtml.includes('No historical price records available for TCS.'),
      'PriceChart renders EmptyState for empty candles array'
    );

    const emptyBareArrayResult = resolveHistoryState({
      status: 'fulfilled',
      value: [],
    });
    assert(emptyBareArrayResult.loading === false, 'Empty bare array clears loading state');
    assert(emptyBareArrayResult.error === null, 'Empty bare array produces null error');
    assert(emptyBareArrayResult.data.length === 0, 'Empty bare array yields empty data array');

    // 4. Malformed payloads without a valid candles array
    const malformedCases = [
      { label: 'missing candles key', value: { symbol: 'TCS', count: 0 } },
      { label: 'non-array candles', value: { symbol: 'TCS', candles: 'invalid' } },
      { label: 'null payload', value: null },
      { label: 'undefined payload', value: undefined },
    ];

    for (const testCase of malformedCases) {
      const res = resolveHistoryState({ status: 'fulfilled', value: testCase.value });
      assert(res.loading === false, `Malformed payload (${testCase.label}) clears loading state`);
      assert(
        typeof res.error === 'string' && res.error.length > 0,
        `Malformed payload (${testCase.label}) sets controlled error message`
      );
      assert(
        Array.isArray(res.data) && res.data.length === 0,
        `Malformed payload (${testCase.label}) resets data to empty array`
      );
    }

    const malformedChartHtml = renderToStaticMarkup(
      React.createElement(PriceChart, {
        symbol: 'TCS',
        data: [],
        loading: false,
        error: 'Received malformed historical price data.',
      })
    );
    assert(
      malformedChartHtml.includes('Price Chart Unavailable'),
      'PriceChart renders controlled ErrorState for malformed payload'
    );

    // 5. Rejected API request
    const rejectedResult = resolveHistoryState({
      status: 'rejected',
      reason: new Error('Network timeout'),
    });
    assert(rejectedResult.loading === false, 'Rejected API request clears loading state');
    assert(rejectedResult.error === 'Network timeout', 'Rejected API request surfaces error reason');
    assert(rejectedResult.data.length === 0, 'Rejected API request yields empty data array');

    const rejectedChartHtml = renderToStaticMarkup(
      React.createElement(PriceChart, {
        symbol: 'TCS',
        data: rejectedResult.data,
        loading: rejectedResult.loading,
        error: rejectedResult.error,
      })
    );
    assert(
      rejectedChartHtml.includes('Price Chart Unavailable') &&
        rejectedChartHtml.includes('Network timeout'),
      'PriceChart renders ErrorState with rejection message'
    );

    console.log(`\n🎉 All ${passed}/${total} DEF-10 regression assertions passed.\n`);
  } finally {
    await vite.close();
  }
}

try {
  await runTests();
} catch (err) {
  console.error(err);
  process.exit(1);
}
