// MODE/BASE_URL 单点配置 —— 全项目唯一需要手改的文件。
// local=开发/自用(wx.request 直连 BASE_URL，公网轻量 IP 亦可；体验版真机开调试免合法域名校验)
// cloud=微信云托管 callContainer(免域名免备案)——2026-12-13 起云托管欠费停服，暂不可用，
//       续费恢复或域名备案落地前勿切回。
module.exports = {
  MODE: 'local',  // 'local'=直连 | 'cloud'=云托管 callContainer(欠费停用中)
  ENV_ID: 'prod-d3gbumhx366e6b5e7', // 微信云托管环境 ID(停服中,仅留档)
  BASE_URL: 'http://43.142.30.192:8000' // 腾讯云轻量 B1' 后端(2026-12-13 迁移,公网直连)
};
