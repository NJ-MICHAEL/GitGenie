const form = document.querySelector('form');
const steps = [...form.querySelectorAll('section')];
const progress = document.querySelectorAll('li');
const back = document.querySelector('#back');
const next = document.querySelector('button[type=submit]');
const message = document.querySelector('#error');
let current = 0;

function show(index, focus = true) {
  current = index;
  steps.forEach((section, i) => {
    section.hidden = i !== index;
    if (i === index) progress[i].setAttribute('aria-current', 'step');
    else progress[i].removeAttribute('aria-current');
  });
  back.hidden = index === 0;
  next.textContent = index === steps.length - 1 ? 'Finish setup' : 'Continue →';
  if (focus) steps[index].querySelector('h1').focus();
}
form.noValidate = true;
show(0, false);
back.onclick = () => show(current - 1);
form.onsubmit = async event => {
  event.preventDefault();
  if (next.disabled) return;
  message.textContent = '';
  const {password, confirm} = form.elements;
  confirm.setCustomValidity(password.value === confirm.value ? '' : 'Passwords must match.');
  for (const field of steps[current].querySelectorAll('input,select')) {
    if (!field.reportValidity()) return;
  }
  if (current < steps.length - 1) return show(current + 1);
  back.disabled = next.disabled = true;
  next.textContent = 'Checking GitHub…';
  try {
    const result = await fetch('/setup', {
      method: 'POST', body: new URLSearchParams(new FormData(form)), redirect: 'manual'
    });
    if (result.type === 'opaqueredirect' || result.status === 409) {
      form.reset();
      location.replace('/');
      return;
    }
    const html = new DOMParser().parseFromString(await result.text(), 'text/html');
    const error = html.querySelector('#error')?.textContent || 'Refresh the page to get a new setup session.';
    show(error.includes('repository') ? 1 : error.includes('password') ? 2 : 0);
    message.textContent = error;
  } catch {
    message.textContent = 'Connection interrupted. Check GenieDesk and try again.';
  } finally {
    back.disabled = next.disabled = false;
    show(current, false);
  }
};
