export default {
  status: '非アクティブのため削除済み',
  allPlugins: '削除されたすべてのプラグイン',
  policyTitle: '{{count}} 日間非アクティブだとプラグインが削除されます',
  policyDescription:
    'すべてのボットが {{count}} 日間連続でメッセージを受信しなかった場合、このワークスペースのプラグインはすべて停止・アンインストールされます。設定とデータは保持され、いつでも再インストールできます。',
  policyEta:
    '最新のアクティビティに基づくと、次のクリーンアップは{{relative}}（{{time}}）の予定です。',
  policyDue:
    'このワークスペースは非アクティブの上限に達しました。次のクリーンアップまでにメッセージがなければプラグインは削除されます。',
  paidPlansUnaffected: '有料プランは対象外です。',
  upgradePlan: 'プランをアップグレード',
  summaryTitle: '{{count}} 個のプラグインが非アクティブのため削除されました',
  summaryDescription:
    '{{days}} 日間メッセージを受信しませんでした。設定とデータは保持されています。再インストールすると再び使えます。',
  restoreAll: 'すべて復元',
  restore: '再インストール',
  bannerTitle: '{{count}} 個のプラグインが非アクティブのため自動削除されました',
  bannerDescription:
    '{{days}} 日間メッセージがなかったため、{{time}} にこのワークスペースのプラグインを停止・アンインストールしました。設定とデータは保持されています。',
  goRestore: '復元する',
  dismiss: '閉じる',
  dismissFailed: '通知を閉じられませんでした',
  detailDescription:
    'このプラグインは実行されていません。再インストールすると再び使えます。',
  reasonLabel: '理由',
  timeLabel: '削除日時',
  reasonIdle: '{{count}} 日間メッセージを受信しなかったため',
  reasonIdleGeneric: 'ワークスペースが非アクティブだったため',
  reasonOther: 'システムにより削除',
  dataKept:
    '設定、権限、保存データは保持されています。再インストールすると元の状態に戻ります。',
  docsUnavailable:
    'ドキュメントはプラグインを再インストールすると表示されます。',
  restoreTitle: '{{name}} を再インストール中',
  restoreAllTitle: '削除されたプラグインを再インストール中',
  restoringStage: '実行環境を準備中',
  restoreComplete: 'プラグインを再インストールしました',
  restoreCompleteDescription:
    '設定とデータを復元しました。非アクティブ期間のカウントは今から再開します。',
  restoreSuccess: 'プラグインを再インストールしました',
  restoreFailed: 'プラグインの再インストールに失敗しました。',
};
