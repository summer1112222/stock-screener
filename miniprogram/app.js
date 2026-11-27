// 蓬蒿者 —— stock-screener 随身客户端（个人主体自用→转正式上架方案A,2026-11-21）
// 合规：本小程序只是既有 FastAPI 后端的只读展示层，disclaimer 由后端 _wrap 管道
// 照常返回，页脚原样显示；不荐股、不输出买卖点、不下单。
App({
  onLaunch() {
    // cloud 模式：初始化云托管 callContainer 能力(免合法域名免备案)。
    // 守卫式：init 失败不阻断启动，后续 callContainer 失败走 api.js 统一 ERR_MSG。
    const { MODE, ENV_ID } = require('./config.js');
    if (MODE === 'cloud' && ENV_ID) {
      try {
        wx.cloud.init({ env: ENV_ID });
      } catch (e) { /* 静默：降级为请求层统一报错 */ }
    }
  }
});
