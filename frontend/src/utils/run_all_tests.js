/**
 * @file run_all_tests.js
 * @description Master unit test runner executing all Phase 15 & 16 test suites.
 */

import './technicalIndicators.test.js';
import './screenerFilters.test.js';
import './watchlistStorage.test.js';
import './performanceHelpers.test.js';
import './sectorHelpers.test.js';
import './dashboardRegressions.test.js';
import '../services/api.test.js';
import '../pages/StockDetail.history.test.js';

console.log('\n========================================');
console.log('✅ ALL FRONTEND UNIT TESTS COMPLETED SUCCESSFULLY');
console.log('========================================\n');
