<!-- 试运行水印：内容区右上角的四分之一圆，圆心在盒子右上角。
     盒子多大圆就跟着多大，钉在内容区右上角就总是正好露出四分之一。
     它只负责画，不接收任何点击：点圆里的空白处弹公告由主布局判断，
     这样压在它上面的按钮、文字照常能点、能选。
     圆的半径是边长的 112/120，主布局按这个比例算点没点在圆里，改图要一起改。 -->
<template>
  <svg class="trial-wm" viewBox="0 0 120 120" aria-hidden="true" focusable="false">
    <circle cx="120" cy="0" r="112" fill="#ae0b2a" fill-opacity=".06"
            stroke="#ae0b2a" stroke-opacity=".28" stroke-width="1.5" />
    <circle cx="120" cy="0" r="104" fill="none"
            stroke="#ae0b2a" stroke-opacity=".14" stroke-width="1" />
    <text x="76" y="44" transform="rotate(45 76 44)" text-anchor="middle"
          dominant-baseline="middle" font-size="22" font-weight="700"
          fill="#ae0b2a" fill-opacity=".5">试运行</text>
  </svg>
</template>

<style scoped>
.trial-wm { display: block; pointer-events: none; user-select: none; }
</style>
