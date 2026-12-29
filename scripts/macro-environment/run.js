#!/usr/bin/env node
/**
 * 一键执行：采集 + 报告 + 更新标记
 * 用法: node run.js <daily|weekly|monthly|yearly> [--date YYYY-MM-DD]
 * 滚动日报: node run.js daily --as-of ISO_TIMESTAMP
 */

const { execFileSync } = require('child_process');
const path = require('path');

const SCRIPTS_DIR = __dirname;

function run(period, extraArgs) {
  console.error(`\n🚀 执行 ${period} 报告流程\n`);

  console.error('━━━ Step 1/2: 采集新闻 ━━━');
  try {
    execFileSync(process.execPath, [path.join(SCRIPTS_DIR, 'collect.js'), period, ...extraArgs], {
      stdio: 'inherit',
      timeout: 120000,
      env: process.env,
    });
  } catch (err) {
    console.error('采集失败:', err.message);
    process.exit(1);
  }

  console.error('\n━━━ Step 2/2: 生成报告 ━━━');
  try {
    const output = execFileSync(process.execPath, [path.join(SCRIPTS_DIR, 'report.js'), period, ...extraArgs], {
      encoding: 'utf-8',
      timeout: 30000,
      env: process.env,
    });
    console.log(output);
  } catch (err) {
    console.error('报告生成失败:', err.message);
    process.exit(1);
  }

  console.error('\n✅ 完成');
}

const args = process.argv.slice(2);
const period = args[0];
const dateIndex = args.indexOf('--date');
const refDate = dateIndex >= 0 ? args[dateIndex + 1] : null;
const asOfIndex = args.indexOf('--as-of');
const asOf = asOfIndex >= 0 ? args[asOfIndex + 1] : null;
if (!period || !['daily', 'weekly', 'monthly', 'yearly'].includes(period)) {
  console.error('用法: node run.js <daily|weekly|monthly|yearly> [--date YYYY-MM-DD]');
  process.exit(1);
}
if (refDate && !/^\d{4}-\d{2}-\d{2}$/.test(refDate)) {
  console.error('日期格式必须为 YYYY-MM-DD');
  process.exit(1);
}
if (asOfIndex >= 0 && (period !== 'daily' || dateIndex >= 0 || !Number.isFinite(Date.parse(asOf)))) {
  console.error('--as-of 需要 ISO 时间戳，仅用于滚动日报');
  process.exit(1);
}

run(period, asOf ? ['--as-of', asOf] : refDate ? ['--date', refDate] : []);
