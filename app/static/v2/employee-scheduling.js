(() => {
  const scheduling = document.querySelector('.compact-scheduling');
  const stopDialog = document.querySelector('#end-eligibility');
  const startDialog = document.querySelector('#reactivate-eligibility');
  const stopButton = document.querySelector('[data-dialog-open="end-eligibility"]');
  const startButton = document.querySelector('[data-dialog-open="reactivate-eligibility"]');
  if (scheduling && stopDialog && startDialog && stopButton && startButton) {
    stopDialog.querySelector('h2').textContent = stopButton.textContent = 'Stop scheduling';
    const dates = document.createElement('section');
    dates.className = 'v2-card employee-section';
    dates.setAttribute('aria-labelledby', 'scheduling-dates-title');
    const heading = document.createElement('h2');
    heading.id = 'scheduling-dates-title';
    heading.textContent = 'Scheduling dates';
    const help = document.createElement('p');
    help.textContent = 'Choose the first workday. You can change it anytime. Use Stop scheduling to pause shifts without removing the employee from the board.';
    const startForm = startDialog.querySelector('form');
    const startDate = startForm.elements.eligible_date;
    const openPeriod = [...document.querySelectorAll('dialog[id^="edit-eligibility-"] form')]
      .find(period => !period.elements.end_date.value);
    const trainingSection = document.querySelector('#training');
    const trainingDate = trainingSection?.querySelector('[name="first_schedule_date"]');
    const configuredStart = openPeriod?.elements.start_date.value || trainingDate?.value;
    startDate.value = configuredStart || '';
    startForm.elements.namedItem('action').value = 'start';
    startDate.parentElement.firstChild.textContent = 'First workday ';
    startForm.querySelector('p').remove();
    const save = startForm.querySelector('[type="submit"]');
    save.textContent = 'Save start date';
    startForm.querySelector('.v2-dialog__actions').replaceWith(save);
    startForm.classList.add('employee-training-transition');
    const actions = document.createElement('div');
    actions.className = 'schedule-settings__links';
    actions.append(stopButton);
    dates.append(heading, help, startForm, actions);
    startButton.remove();
    (trainingSection || scheduling).before(dates);
    if (trainingSection) {
      const training = document.createElement('details');
      training.className = 'v2-card employee-section';
      training.open = !!trainingSection.querySelector('.employee-training-duration');
      const summary = document.createElement('summary');
      summary.textContent = 'Training and shift transfers';
      training.append(summary);
      trainingSection.before(training);
      training.append(trainingSection);
      const trainingButton = trainingSection.querySelector('button[value="start"]');
      if (trainingButton) trainingButton.textContent = 'Start training';
    }
    const stopForm = stopDialog.querySelector('form');
    const resume = document.createElement('label');
    resume.textContent = 'First day back (optional)';
    const resumeDate = document.createElement('input');
    resumeDate.type = 'date';
    resumeDate.name = 'resume_date';
    resume.append(resumeDate);
    const stopHelp = stopForm.querySelector('p');
    stopHelp.before(resume);
    stopHelp.textContent = 'The last workday and the first day back can both be scheduled. Leave the return date blank if it’s unknown. Existing shifts are kept for review.';
    stopForm.querySelector('[type="submit"]').textContent = 'Save scheduling dates';
  }
  const form = document.querySelector('.compact-scheduling__form');
  if (!form) return;
  const shifts = form.elements.shifts_per_week;
  const date = form.querySelector('[data-allocation-date]');
  const updateDate = () => {
    const changed = shifts.dataset.newProfile !== 'true' && shifts.value !== shifts.dataset.currentAllocation;
    date.hidden = !changed;
    date.querySelector('input').required = changed;
  };
  shifts.addEventListener('input', updateDate);
  updateDate();
  document.querySelectorAll('[form="employee-settings"]').forEach(field => {
    field.addEventListener('input', () => form.dispatchEvent(new Event('input', {bubbles:true})));
    field.addEventListener('change', () => form.dispatchEvent(new Event('change', {bubbles:true})));
  });
})();
