// MODE/BASE_URL 单点配置 —— 全项目唯一需要手改的文件。
// 在家（手机同 Wi-Fi）：local 模式，BASE_URL=http://<本机局域网IP>:8000
// 在外/正式：cloud 模式（微信云托管 wx.cloud.callContainer，免合法域名免备案，ENV_ID 必填）
// 在外且无云环境：内网穿透地址（HTTP 即可，开发者工具/真机开调试模式不校验合法域名与证书）
module.exports = {
  MODE: 'local',   // 'local'=开发(局域网 wx.request) | 'cloud'=正式(云托管 callContainer)
  ENV_ID: 'prod-d3gbumhx366e6b5e7', // 微信云托管环境 ID(2026-11-27 Gate 0 开通实得)
  BASE_URL: 'http://192.168.1.6:8000' // 本机局域网 IP(2026-11-20 ipconfig 实查;DHCP 变网段时需改此值)
};
