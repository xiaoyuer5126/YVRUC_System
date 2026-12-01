<!-- 用户协议 / 隐私政策的整页。不登录也能打开：登录页底部就链到这里，
     没同意之前人得先看得到写了什么。正文只有中文，界面上的几个字随语言切换。 -->
<template>
  <div class="legal-wrap">
    <header class="legal-top">
      <a class="brand" href="/">
        <img class="logo" src="/logo-mark.png" alt="" />
        <span>{{ t('志愿服务管理平台') }}</span>
      </a>
      <nav class="switch">
        <router-link v-for="d in docs" :key="d.path" :to="d.path"
                     :class="{ on: d.path === doc.path }">{{ t(d.title) }}</router-link>
      </nav>
    </header>
    <main class="legal-main">
      <el-card class="legal-card" shadow="never">
        <MarkdownDoc :source="doc.body" />
      </el-card>
    </main>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { t } from '../i18n'
import { LEGAL_DOCS } from '../legal'
import MarkdownDoc from '../components/MarkdownDoc.js'

const route = useRoute()
const docs = Object.values(LEGAL_DOCS)
const doc = computed(() => docs.find(d => d.path === route.path) || LEGAL_DOCS.terms)
</script>

<style scoped>
.legal-wrap { min-height: 100vh; background: #f5f6f8; }
.legal-top {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 12px 16px; background: var(--el-color-primary); color: #fff;
}
.brand { display: flex; align-items: center; gap: 8px; color: #fff; text-decoration: none; font-weight: 600; }
.logo { width: 28px; height: 28px; }
.switch { display: flex; gap: 16px; }
.switch a { color: rgba(255,255,255,.8); text-decoration: none; }
.switch a.on { color: #fff; font-weight: 600; }
.legal-main { max-width: 820px; margin: 0 auto; padding: 16px; }
.legal-card { border-radius: 4px; }
</style>
