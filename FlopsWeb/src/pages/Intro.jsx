import { Link } from 'react-router-dom';
import PublicHeader from '../components/PublicHeader.jsx';
import { useAuthContext } from '../userSystem/app/index.js';
import './Intro.css';

export default function Intro() {
  const { user } = useAuthContext();

  return (
    <div className="intro-page">
      <PublicHeader />
      <div className="intro-content">
        <main>
          <section className="intro-hero" aria-labelledby="intro-title">
            <h1 id="intro-title">让最复杂的工作，也能在出租车、跑步机、沙滩长椅上完成。</h1>
            <p className="intro-subtitle">Flops 是以你为中心的 AI 管家：你说要什么，剩下它安排、执行、回报。</p>
            <p className="intro-description">不是 coding agent，也不是待办清单。</p>
            <p className="intro-description"><strong>官方实例：</strong>最省事，登录就能用。<strong>自托管：</strong>整件事都跑在你自己的机器上。</p>
            <p className="intro-description"><strong>而你的设备是它的手，不是客人</strong>——每一台电脑、服务器都可以接进来干活。</p>
            <nav className="intro-actions" aria-label="开始使用 Flops">
              <Link className="intro-button intro-button--primary" to={user ? '/' : '/login'}>{user ? '进入应用' : '登录 / 进入'}</Link>
            </nav>
          </section>

          <ol className="intro-steps" aria-label="Flops 的三个动作">
            <li>
              <span className="intro-step-number" aria-hidden="true">01</span>
              <p>把复杂的事压成你一眼看完的一小段<span className="intro-step-term">（压缩呈报）</span></p>
            </li>
            <li>
              <span className="intro-step-number" aria-hidden="true">02</span>
              <p>把你的宏观意图拆成具体动作，交给能碰到设备的一方<span className="intro-step-term">（展开派发）</span></p>
            </li>
            <li>
              <span className="intro-step-number" aria-hidden="true">03</span>
              <p>记住你是谁、有什么在跑、卡在哪、什么时候该回来找你<span className="intro-step-term">（中间持有）</span></p>
            </li>
          </ol>

          <section className="intro-framework" aria-labelledby="intro-promise">
            <h2 id="intro-promise">它不把信息丢给你，它把决定交给你。</h2>
            <p>Flops 是 flops-agent 框架之上的一个具体实现（我们自己那一个）；同一个框架还能用来做企业级 agent 自动化、别的个人助理工具——那是它的用法，不是它的边界。</p>
          </section>
        </main>

        <footer className="intro-footer">
          <span>© {new Date().getFullYear()} Flops</span>
          <nav className="intro-footer-links" aria-label="更多资源">
            <a href="https://flops-agent.xenotech.studio" target="_blank" rel="noreferrer">框架官网</a>
            <a href="https://github.com/Xenotech-Studio/flops-agent" target="_blank" rel="noreferrer">GitHub</a>
            <a href="https://pypi.org/project/flops-agent/" target="_blank" rel="noreferrer">PyPI</a>
            <Link to="/docs">文档</Link>
          </nav>
        </footer>
      </div>
    </div>
  );
}
