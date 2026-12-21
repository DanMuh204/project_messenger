INSERT INTO dialogs (dialog_id, participant_a, participant_b)
VALUES (
    '02d872d1-64ad-4e68-939a-14de22ccf346',
    '5725a908-8c45-43c5-8f0d-86324c838cf4',
    'df9b924b-292e-4901-b5a8-8342c78c012e'
)
ON CONFLICT (dialog_id) DO NOTHING;
