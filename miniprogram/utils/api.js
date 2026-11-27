// 请求封装 —— 超时/单次重试/后端不可达文案，双传输模式(local/cloud)。
// 合约：resolve 整个 _wrap 后的 JSON（含 data/update_time/disclaimer）；
// 网络层失败或 statusCode>=400 统一 reject Error('后端不可达（本机服务开着吗？）')。
// retry=true 时失败自动重发一次（对齐网页版 _qsFetch 行为，quality 冷缓存场景用）。
// 双模：local=生产默认 wx.request 拼 BASE_URL；cloud=云托管 wx.cloud.callContainer
//   直传 path（免合法域名免备案，基础库 >=2.23.0，须走该 API）。未知 mode 回落 local。
//   网络层错误统一 ERR_MSG，不把 callContainer 原始错误对象漏给页面。
// CommonJS；setTransport 注入传输函数、setMode 切换模式，均供 node --test。

const { BASE_URL, MODE, ENV_ID } = require('../config.js');

const ERR_MSG = '后端不可达（本机服务开着吗？）';

function defaultTransport(options) {
  return new Promise((resolve, reject) => {
    if (_mode === 'cloud') {
      wx.cloud.callContainer({
        path: options.path,
        method: options.method || 'GET',
        data: options.data,
        header: options.header,
        config: { env: ENV_ID },
        timeout: options.timeout,
        success: resolve,
        fail: reject
      });
    } else {
      wx.request({
        url: options.url,
        timeout: options.timeout,
        method: options.method || 'GET',
        success: resolve,
        fail: reject
      });
    }
  });
}

let _transport = defaultTransport;
let _mode = MODE;

function setTransport(fn) {
  _transport = fn;
}

function setMode(m) {
  _mode = m;
}

function _attempt(opts) {
  return _transport(opts).then((res) => {
    if (!res || typeof res.statusCode !== 'number' || res.statusCode >= 400) {
      throw new Error(ERR_MSG);
    }
    return res;
  });
}

function request(opts) {
  let options;
  if (_mode === 'cloud') {
    // cloud：path 直传 callContainer，不拼 BASE_URL；data/header 透传
    options = {
      path: opts.path,
      method: opts.method || 'GET',
      data: opts.data,
      header: opts.header,
      timeout: opts.timeout === undefined ? 90000 : opts.timeout
    };
  } else {
    options = {
      url: BASE_URL + opts.path,
      timeout: opts.timeout === undefined ? 90000 : opts.timeout,
      method: opts.method || 'GET'
    };
  }
  const attempt = () => _attempt(options).then((res) => res.data);
  return attempt().catch((err) => {
    if (opts.retry) {
      return attempt().catch(() => { throw new Error(ERR_MSG); });
    }
    throw err && err.message === ERR_MSG ? err : new Error(ERR_MSG);
  });
}

module.exports = { request, setTransport, setMode };
