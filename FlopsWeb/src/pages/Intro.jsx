import { Fragment } from 'react';
import usePublicCopy from '../hooks/usePublicCopy.js';
import { INTRO_COPY } from '../i18n/publicCopy.js';
import { Link } from 'react-router-dom';
import PublicHeader from '../components/PublicHeader.jsx';
import { useAuthContext } from '../userSystem/app/index.js';
import './Intro.css';

export default function Intro() {
  const { t, path } = usePublicCopy(INTRO_COPY);
  const { user } = useAuthContext();

  return (
    <div className="intro-page">
      <PublicHeader />
      <div className="intro-content">
        <main>
          <section className="intro-hero" aria-labelledby="intro-title">
            <h1 id="intro-title">{t("你与所有 AI Agent 的工作，一个入口。").split('\n').map((line, index) => (
              <Fragment key={index}>
                {index > 0 && <><br className="intro-title-break" />{' '}</>}
                {line}
              </Fragment>
            ))}</h1>
            <p className="intro-subtitle">{t("Flops 是你的 AI Agent，也是你使用整个 AI 工作生态的统一入口。")}</p>
            <p className="intro-description">{t("它能直接使用你的电脑、浏览器和开发环境，也能调用 Codex、Claude Code 等专业 Agent，利用你已有的工具和计算资源完成工作。")}</p>
            <p className="intro-description">{t("从任务规划、实际执行到成果整理，你可以把工作交给 Flops，也可以通过文档、代码和任务界面直接参与其中。")}</p>
            <p className="intro-description">{t("不必围绕各种 AI 工具切换工作。让它们围绕你工作。")}</p>
            <p className="intro-description"><strong>{t("官方实例：")}</strong>{t("最省事，登录就能用。")}<strong>{t("自托管：")}</strong>{t("整件事都跑在你自己的机器上。")}</p>
            <p className="intro-description"><strong>{t("而你的设备是它的手，不是客人")}</strong>{t("——每一台电脑、服务器都可以接进来干活。")}</p>
            <nav className="intro-actions" aria-label={t("开始使用 Flops")}>
              <Link className="intro-button intro-button--primary" to={user ? '/' : path('/login')}>{t("开始使用")}</Link>
              <a className="intro-button" href="#intro-tools">{t("了解 Flops")}</a>
              <Link className="intro-button" to={path('/docs')}>{t("查看文档")}</Link>
            </nav>
          </section>

          <section className="intro-framework" aria-labelledby="intro-tools">
            <h2 id="intro-tools">{t("不只是对话，真正使用你的工具。")}</h2>
            <p className="intro-description">{t("Flops 能够连接你的计算机，访问文件、运行命令、操作浏览器，并使用你已经安装的开发工具。")}</p>
            <p className="intro-description">{t("它可以自己完成任务，也可以把专业工作交给 Codex、Claude Code 等其他 Agent。")}</p>
            <p className="intro-description">{t("你不需要坐在执行任务的电脑前。通过 Flops，你可以从不同设备访问同一个 Agent，并使用已经连接的计算资源。")}</p>
            <p className="intro-description">{t("你的设备和工具，都是 Flops 可以为你使用的能力。")}</p>
          </section>

          <section className="intro-framework" aria-labelledby="intro-collaboration">
            <h2 id="intro-collaboration">{t("不只交代任务，也能一起动手。")}</h2>
            <p className="intro-description">{t("并不是所有工作都适合在聊天框里完成。")}</p>
            <p className="intro-description">{t("Flops 提供了一系列为人与 AI Agent 共同使用而设计的应用：")}</p>
            <p className="intro-description"><strong>Planning & FlowTask</strong>{t("：将目标组织成可查看、可调整的任务与计划。")}</p>
            <p className="intro-description"><strong>CoWriter & FlowDoc</strong>{t("：你和 Agent 可以围绕同一份文档阅读、编写和修改内容。")}</p>
            <p className="intro-description"><strong>CoCoder</strong>{t("：直接查看项目文件、代码与修改结果，和 Agent 一起处理实际开发工作。")}</p>
            <p className="intro-description"><strong>FlowBase</strong>{t("：让工作数据不再只是对话里的文字，而可以被结构化地组织和使用。")}</p>
            <p className="intro-description">{t("你可以让 Flops 自己动手，也可以随时回到这些界面亲自参与。")}</p>
            <p className="intro-description">{t("委托或协作，由你决定。")}</p>
          </section>

          <section className="intro-framework" aria-labelledby="intro-choice">
            <h2 id="intro-choice">{t("你的 AI，你的选择。")}</h2>
            <p className="intro-description">{t("Flops 不要求你放弃熟悉的工具，也不试图替代所有专业 Agent。")}</p>
            <p className="intro-description">{t("你可以选择不同的模型，连接自己的电脑与计算资源，并根据需求扩展 Agent 的能力。")}</p>
            <p className="intro-description">{t("Flops 由独立的开源 Agent Framework 驱动。我们希望让它逐渐成为一个更加开放、可扩展的 AI 工作环境，让更多人能够参与探索人与 Agent 的新工作方式。")}</p>
            <nav className="intro-actions" aria-label={t("进一步了解 Flops")}>
              <Link className="intro-button intro-button--primary" to={user ? '/' : path('/login')}>{t("开始使用 Flops")}</Link>
              <Link className="intro-button" to={path('/docs/build/architecture')}>{t("了解架构与扩展")}</Link>
            </nav>
          </section>

        </main>

        <footer className="intro-footer">
          <span>© {new Date().getUTCFullYear()} Flops</span>
          <nav className="intro-footer-links" aria-label={t("更多资源")}>
            <a href="https://flops-agent.xenotech.studio" target="_blank" rel="noreferrer">{t("框架官网")}</a>
            <a href="https://github.com/Xenotech-Studio/flops-agent" target="_blank" rel="noreferrer">GitHub</a>
            <a href="https://pypi.org/project/flops-agent/" target="_blank" rel="noreferrer">PyPI</a>
            <Link to={path('/docs')}>{t("文档")}</Link>
          </nav>
        </footer>
      </div>
    </div>
  );
}
