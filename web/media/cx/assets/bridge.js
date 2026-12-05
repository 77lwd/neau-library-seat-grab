/* 和外层页面通信：动画播完 / 被跳过时通知父窗口收幕。
   动画本体（animation.js）不认识父窗口，这里只监听它给 .window 加的 finished 类。 */
(function () {
  'use strict';
  function post(msg) {
    try { parent.postMessage(msg, '*'); } catch (e) {}
  }

  var root = document.querySelector('.window');
  post('cx-ready');
  if (!root) { post('cx-done'); return; }

  if (root.classList.contains('finished')) { post('cx-done'); return; }

  var obs = new MutationObserver(function () {
    if (root.classList.contains('finished')) {
      obs.disconnect();
      post('cx-done');
    }
  });
  obs.observe(root, { attributes: true, attributeFilter: ['class'] });

  /* 兜底：动画脚本没起来（素材 404、解码失败）时，4 秒后自己认输，
     让父窗口把界面放出来，别把用户锁在黑屏上。
     判据是它有没有在跑时间轴——正常播放时 dataset.elapsed 每秒都在变。 */
  setTimeout(function () {
    var t = Number(root.dataset.elapsed || 0);
    if (!(t > 0.4)) {
      obs.disconnect();
      post('cx-done');
    }
  }, 4000);
})();
