// A disposable React Native test entry. The agent supplies data, never source code.
import 'react-native-gesture-handler';
import React from 'react';
import {AppRegistry, Button, View, Keyboard, TextInput} from 'react-native';
import {GestureHandlerRootView} from 'react-native-gesture-handler';
import {SafeAreaProvider} from 'react-native-safe-area-context';
import {NavigationContainer} from '@react-navigation/native';
import {createStackNavigator} from '@react-navigation/stack';
import {QueryClient, QueryClientProvider} from '@tanstack/react-query';
import {IntlProvider} from 'react-intl';
import Files from 'react-native-blob-util';
import {name} from './app.json';

const {fs} = Files;
// A missing mock must never fall through to the app's normal HTTP transport.
const offline = () => { throw Error('Offline UI preview'); };
global.fetch = global.WebSocket = global.XMLHttpRequest = offline;
const Stack = createStackNavigator();
const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
const api = require(__API__);
const Screen = require(__SCREEN__).default;
const Overlay = __OVERLAY__;
const messages = __MESSAGES__;
const events = fs.dirs.DocumentDir + '/lumon-events';
let state;
let changed = false;
async function request(args, write) {
  if (!Object.values(args).some(v => String(v) === state.reference)) {
    throw Error('Unassigned QA reference');
  }
  if (write && changed) throw Error('Repeated local submission');
  if (write) changed = true;
  await fs.appendFile(events, write ? 'write\n' : changed ? 'read-after\n' : 'read\n', 'utf8');
  if (state.status >= 400) throw Object.assign(Error('QA response'), {status: state.status});
  return write ? {} : changed ? state.after : state.response;
}

// For non-ASCII text, deliver a synthetic change event only to a focused, non-secret
// control in this disposable preview. No pasteboard, login form or shared keyboard.
const renderInput = TextInput.render;
if (renderInput) TextInput.render = function(props, ref) {
  const focus = props.onFocus;
  return renderInput({...props, onFocus(event) {
    focus?.(event);
    if (!props.secureTextEntry && props.onChangeText) {
      const field = TextInput.State.currentlyFocusedInput();
      const timer = setInterval(async () => {
        if (!field || TextInput.State.currentlyFocusedInput() !== field) return clearInterval(timer);
        const inbox = fs.dirs.DocumentDir + '/lumon-input';
        if (!await fs.exists(inbox)) return;
        clearInterval(timer);
        const text = await fs.readFile(inbox, 'utf8');
        await fs.unlink(inbox);
        if (TextInput.State.currentlyFocusedInput() === field) {
          props.onChangeText(text);
          Keyboard.dismiss();
        }
      }, 250);
    }
  }}, ref);
};

function Launcher({navigation}) {
  return <View style={{flex: 1, justifyContent: 'center', backgroundColor: 'white'}}>
    <Button title="Open test record" onPress={() => navigation.navigate('Preview', state.params)}/>
  </View>;
}
function Preview() {
  const [ready, setReady] = React.useState(false);
  React.useEffect(() => {
    fs.readFile(fs.dirs.MainBundleDir + '/lumon-data.json', 'utf8').then(async raw => {
      state = JSON.parse(raw);
      await fs.writeFile(events, '', 'utf8');
      api[state.query] = args => request(args, false);
      if (state.mutation) api[state.mutation] = args => request(args, true);
      setReady(true);
      __HIDE_SPLASH__
    });
  }, []);
  if (!ready) return null;
  return <GestureHandlerRootView style={{flex:1}}><SafeAreaProvider>
    <IntlProvider locale={state.locale} messages={messages}>
      <QueryClientProvider client={client}>
        <NavigationContainer>
          <Stack.Navigator screenOptions={{headerShown:false, animationEnabled:false}}>
            <Stack.Screen name="Launcher" component={Launcher}/>
            <Stack.Screen name="Preview" component={Screen}/>
          </Stack.Navigator>
        </NavigationContainer>
        {Overlay && <Overlay/>}
      </QueryClientProvider>
    </IntlProvider>
  </SafeAreaProvider></GestureHandlerRootView>;
}
AppRegistry.registerComponent(name, () => Preview);
