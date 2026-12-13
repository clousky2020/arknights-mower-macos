<script setup>
import { storeToRefs } from 'pinia'
import { useConfigStore } from '@/stores/config'
import TaskField from '../kit/TaskField.vue'
import TaskFields from '../kit/TaskFields.vue'

// MAA 公招·刷高星：由 MAA 自动公招模块执行，与 Mower 自研公招相互独立。
const { maa_recruit_express } = storeToRefs(useConfigStore())

// 「3 星首选标签」候选，取自 MAA 原版的普通标签列表。
const firstTagOptions = [
  '近战位',
  '远程位',
  '先锋干员',
  '近卫干员',
  '狙击干员',
  '重装干员',
  '医疗干员',
  '辅助干员',
  '术师干员',
  '治疗',
  '费用回复',
  '输出',
  '生存',
  '群攻',
  '防护',
  '减速'
].map((tag) => ({ label: tag, value: tag }))
</script>

<template>
  <TaskFields>
    <TaskField
      label="最大招募次数"
      help="一次成功招募计 1 次，刷新重 roll 不计入；设成当天想完成的栏位数即可。开启后每天随 MAA 日常自动执行一次。"
    >
      <mower-input-number
        v-model:value="maa_recruit_express.times"
        :min="1"
        :max="512"
        :input-props="{ 'aria-label': 'MAA 公招最大招募次数' }"
      >
        <template #suffix>次</template>
      </mower-input-number>
    </TaskField>
    <TaskField
      label="自动确认星级"
      help="勾选的星级才会自动点选并确认招募。3 星勾选＝把三星当作刷新目标重 roll 赌高星（不直接自动招）；5/6 星不勾选时，MAA 只发通知并跳过该栏，标签保留、你可事后手动招。"
    >
      <div class="maa-recruit-checks">
        <n-checkbox v-model:checked="maa_recruit_express.confirm_level3">自动确认 3 星</n-checkbox>
        <n-checkbox v-model:checked="maa_recruit_express.confirm_level4">自动确认 4 星</n-checkbox>
        <n-checkbox v-model:checked="maa_recruit_express.confirm_level5">自动确认 5 星</n-checkbox>
        <n-checkbox v-model:checked="maa_recruit_express.confirm_level6">自动确认 6 星</n-checkbox>
      </div>
    </TaskField>
    <TaskField label="公招行为">
      <div class="maa-recruit-checks">
        <n-checkbox v-model:checked="maa_recruit_express.refresh">自动刷新 3 星 Tags</n-checkbox>
        <n-checkbox v-model:checked="maa_recruit_express.expedite">自动使用加急许可</n-checkbox>
        <n-checkbox v-model:checked="maa_recruit_express.level3_time_740">
          3 星设置 7:40 而非 9:00
        </n-checkbox>
        <n-checkbox v-model:checked="maa_recruit_express.preserve_robot">
          手动确认 1 星（保留支援机械）
        </n-checkbox>
      </div>
    </TaskField>
    <TaskField
      v-if="maa_recruit_express.expedite"
      label="加急后继续普通招募"
      inline
      help="加急阶段结束（加急用完或达到最大次数）后，再串一个不加急的公招任务，用剩余招募券把栏位填满（挂到招募时限自然结束），避免栏位空着。"
    >
      <n-switch
        v-model:value="maa_recruit_express.continue_normal"
        aria-label="MAA 公招加急后继续普通招募"
      />
    </TaskField>
    <TaskField
      label="3 星首选标签"
      help="多选。开启自动确认 3 星后，若某栏的三星组合含所选标签，MAA 会优先点选并招它，用来定向收特定三星干员；不选则三星一律当作刷新目标。"
    >
      <n-select
        v-model:value="maa_recruit_express.first_tags"
        multiple
        clearable
        :options="firstTagOptions"
        placeholder="不选"
        :input-props="{ 'aria-label': 'MAA 公招 3 星首选标签' }"
      />
    </TaskField>
  </TaskFields>
</template>

<style scoped>
.maa-recruit-checks {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
}
</style>
