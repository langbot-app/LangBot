import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { InstallStage, computeStageProgress, mapActionToStage } = loadTs(
  new URL(
    '../../src/app/home/plugins/components/plugin-install-task/install-progress.ts',
    import.meta.url,
  ),
);

test('runtime messages distinguish install and update stages from completion', () => {
  for (const [action, stage] of [
    ['checking plugin update', InstallStage.CHECKING],
    ['preparing plugin install', InstallStage.DOWNLOADING],
    ['downloading plugin package', InstallStage.DOWNLOADING],
    ['validating plugin package', InstallStage.VALIDATING],
    ['inspecting plugin package', InstallStage.INSTALLING_DEPS],
    ['storing plugin package', InstallStage.INSTALLING_DEPS],
    ['persisting the installation', InstallStage.INSTALLING_DEPS],
    ['installing or starting plugin', InstallStage.INSTALLING_DEPS],
    ['applying plugin update', InstallStage.INSTALLING_DEPS],
    ['launching plugin', InstallStage.LAUNCHING],
    ['refreshing plugin components', InstallStage.LAUNCHING],
    ['waiting for plugin to become ready', InstallStage.LAUNCHING],
    ['plugin updated', InstallStage.DONE],
  ]) {
    assert.equal(mapActionToStage(action), stage, action);
  }
});

test('measured bytes take priority over elapsed time and Host estimates', () => {
  const download = {
    stage: InstallStage.DOWNLOADING,
    downloadCurrent: 90,
    downloadTotal: 100,
  };
  const measured = computeStageProgress({
    ...download,
    stageElapsedSeconds: 0,
  });
  assert.equal(measured, 41, '90% of the 5–45% download range');
  for (const reportedProgress of [undefined, 15]) {
    assert.equal(
      computeStageProgress({
        ...download,
        reportedProgress,
        stageElapsedSeconds: 40,
      }),
      measured,
    );
  }
});

test('without bytes the Host estimate is respected within the current stage', () => {
  for (const [stage, reportedProgress, expected] of [
    [InstallStage.DOWNLOADING, 23, 23],
    [InstallStage.INSTALLING_DEPS, 64, 64],
    [InstallStage.DOWNLOADING, -5, 5],
    [InstallStage.DOWNLOADING, 100, 45],
  ]) {
    assert.equal(
      computeStageProgress({
        stage,
        reportedProgress,
        stageElapsedSeconds: 40,
      }),
      expected,
    );
  }
});

test('unmeasured progress advances without crossing into the next stage', () => {
  for (const [stage, start, end] of [
    [InstallStage.DOWNLOADING, 5, 45],
    [InstallStage.INSTALLING_DEPS, 45, 85],
    [InstallStage.INITIALIZING, 85, 88],
    [InstallStage.LAUNCHING, 88, 97],
  ]) {
    const progress = (stageElapsedSeconds, downloadTotal) =>
      computeStageProgress({
        stage,
        stageElapsedSeconds,
        downloadCurrent: 10,
        downloadTotal,
      });
    assert.equal(progress(0), start, stage);
    const waiting = progress(10);
    const stalled = progress(100000);
    assert.ok(start < waiting && waiting <= stalled && stalled < end, stage);
    if (stage === InstallStage.DOWNLOADING) {
      assert.equal(progress(10, 0), waiting, 'a zero total is also unmeasured');
      assert.equal(progress(100000, 0), stalled);
    }
  }
});
